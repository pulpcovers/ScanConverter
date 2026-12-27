# ScanConverter: scanned-book review prototype

A local desktop prototype that imports PDFs, CBZ/ZIP/RAR/CBR image archives, or image
folders into project workspaces, processes selected pages with **Marker VLM /
Surya 2.5**, and shows the scan beside
reviewable OCR text. The current interface edits one whole-book document with
persistent undo/redo, scan navigation, formatting, and review decisions.
Export is not yet available for this editor. Marker can retain formatting such
as italics in its Markdown, but formatting accuracy is not guaranteed.

## Setup (Windows)

Requires 64-bit Windows, Python 3.10 or later, and an internet connection for
initial setup. OCR runs locally on the CPU using a project-owned llama.cpp
server and Surya model. The worker and server run at Windows low CPU priority
so they yield to higher-priority work. This is not a CPU usage limit: OCR can
still use idle CPU capacity and affect memory, disk, or thermal resources.
The tested model files total about 1.3 GiB; model
inference and source pages stay on this machine. GPU acceleration has not been
validated.

From this directory in PowerShell, install Python dependencies:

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
proofreading. It stops the server when processing finishes. Review
LanguageTool's and the JRE's license terms before redistribution.

Review the [Surya model license](https://huggingface.co/datalab-to/surya-ocr-2.5-gguf)
and dependency terms before use or redistribution. The model and code have
separate terms; PySide6 is offered under LGPL/commercial terms. Then run:

```powershell
.\.venv\Scripts\python.exe app.py
```

## Workflow

1. Import a PDF, image archive, or image folder and confirm the page range.
   The app copies the source into a project workspace.
2. Choose **Process / retry pages**. Editing is locked until every selected page
   has completed OCR. Failed pages can be retried.
3. Edit the whole book beside its source scan. Use the formatting controls,
   outline and issue list to navigate and review. Single-click a Book Outline
   entry to jump to its heading in the text, or select it and press Enter.
   The issue list follows book position across issue types; items without a
   reliable book location appear at the end. **Next issue** and Space
   (while the issue list has focus) cycle through visible pending items. Use
   A or R in the issue list to accept or reject. Accept, Reject, and **Mark word correct**
   advance to the next
   visible pending issue, wrapping around; if none remain, it keeps your text
   location. Changes save automatically;
   Undo and Redo remain available after reopening the project.
   **Custom correction...** starts with the original OCR text rather than the
   suggested replacement.
4. Previous/next scan controls browse independently of the text. **Follow
   text** resumes source tracking where the source page is known. Selecting an
   issue also resumes following and displays its source scan when known, even
   if the issue's text has been removed or cannot be mapped into the editor.
5. **Project dictionary** hides matching pending spelling suggestions.
   **Recheck spelling** checks the saved book locally and adds new findings
   without replacing existing decisions. It also detects missing page-boundary
   word-join suggestions in the current text, including formatted fragments,
   Unicode letters, soft hyphens, and common Unicode hyphens/dashes. New joins
   are always pending for review, never automatically applied. New projects
   receive the same check during document initialization. It removes pending or stale unmapped
   spelling issues whose flagged text is no longer present, or which duplicate
   a unique mapped finding with the same text, correction, and source spans.
   Other issue types are not revalidated by spelling recheck. If the book changes during the
   check, the results are discarded. Recheck changes can be undone.

Unsupported OCR markup is protected until explicitly kept as literal text.
Its issue entry shows a text preview, source page when known, and the reason;
hover for a longer excerpt.
For an unclassified OCR heading with supported Markdown formatting, selecting
**Part**, **Chapter**, or **Section** interprets the heading and preserves its
bold and italic formatting; the change can be undone.
Rejecting an automatic removal restores safely mapped numbered headings such as
`2.` as plain text; Undo and Redo remain available.
Some imported review items cannot be mapped safely and are shown as unmapped;
review the corresponding text manually. Select a paragraph-boundary issue to
see text from both sides and the right-hand source scan. **Continue paragraph**
replaces the page-boundary paragraph break with a space; **Separate paragraphs**
inserts or keeps the paragraph break. If a word join crosses the boundary,
resolve it first with **Join word** or **Keep split** (A/R). Resolving the join
also resolves its linked boundary warning. If the word was already joined or
split by hand, the app relocates it from the page boundary so these buttons
still work. When there is no applicable word join, or the text changed too much
to identify it, **Mark resolved** marks the boundary reviewed without changing
the text. These changes save automatically and
support Undo/Redo after reopening. Headings, protected markup, ambiguous source
locations, and stale boundaries are blocked with an explanation rather than
changed automatically. Warnings without an identifiable page pair still require
manual review. Old test projects are not
automatically migrated. The current editor does not support export yet; any
older generated `book.md` is not an export of the edited whole-book document.

Word-join detection does not remove intervening headers or join across headings,
protected markup, or uncertain source locations. Such hyphenated boundaries are
flagged for manual review instead. Accepted, rejected, pending, and stale joins
are retained without duplicate suggestions; explicit paragraph decisions are
also preserved. Existing projects can discover missing joins with **Recheck spelling**.

## Legacy workflow reference

The following legacy page-editor, preview, and export instructions describe
the previous interface and do **not** apply to the current launch interface.
Input-format information below remains applicable.

1. Select **Import > PDF / CBZ / ZIP / RAR / CBR...** or **Import > Image folder...**.
   Check the page order, ignored entries, and inclusive page range, and confirm.
   Enter a project name, which defaults to the filename without its extension,
   or the folder name. The source is copied into a new workspace alongside
   its SQLite project database. Workspace folders use a filesystem-safe version
   of the project name plus a unique suffix; the original name is retained in
   the database. Import also creates a small, named `.scanproject` file in the
   app's `projects` folder, pointing to that workspace.
2. Select **Process / retry pages**. Processing runs in a separate local process;
   each successful page, its layout, and its suggestions are committed together.
   Failed pages remain visible with their error and can be retried. Closing
   during processing stops the worker after confirmation; completed pages and
   decisions are preserved, and an interrupted page starts over on retry. The
   local OCR server runs without a console window while the worker is active.
3. Select a page in the left column to see its scan in the center and
   Marker's Markdown transcription in the right workspace. Below the text,
   switch between **Review text**, **Chapters**, and **Book preview**.
   The review and chapter tabs show book-wide issue counts; **Next issue**
   selects the next item in that mode, moves to its page, and wraps around at
   the end. Review
   issues include pending suggestions and joins and accepted stale items;
   each page join is counted once. Chapter issues include pending candidates
   and accepted entries whose positions are no longer visible.
   In **Review text**, select a per-occurrence LanguageTool spelling suggestion and
   accept, reject, or undo it. If the suggested replacement is wrong, choose
   **Enter correction...** and type the replacement; saving applies it. Undo
   removes the custom correction and restores the original suggestion.
   Spelling suggestions are never applied automatically. Some findings have no
   proposed replacement; use **Enter correction...**, reject them, or add the
   word to the project dictionary. Words with straight
   or curly apostrophes are checked as
   whole words. Older suggestions that split such words are marked stale and
   cannot be accepted; reject or undo any already accepted stale suggestion.
   Marker-detected headers and footers are removed by default;
   they appear as accepted automatic removals in the list. Reject a removal to
   restore it, or use Undo to return it to the automatic default. Review
   against the scan: both OCR classifications and dictionary suggestions can
   be wrong.
   To mark a selected pending word or name correct everywhere in this project,
   choose **Mark word correct**. Matching pending occurrences are hidden and
   excluded from review counts, but saved decisions are not changed. Use
   **Project dictionary...** to add or remove multiple entries, one word per
   line. Matching ignores case and treats straight and curly apostrophes alike.
   Removing an entry reveals its still-pending occurrences again. The dictionary
   is stored in this project only; it does not change automatic word-join logic.
   To check already processed pages without rerunning OCR, choose **Recheck
   spelling**. It replaces pending spelling suggestions page by page with
   LanguageTool results while preserving accepted and rejected decisions,
   removals, and page edits. If interrupted or a check fails, completed pages
   keep their new suggestions; run it again to finish.
   The review and chapter lists also have inline **Accept** and **Reject**
   buttons. With either list focused, press **A** to accept, **R** to reject,
   or **Space** to go to the next pending item, wrapping around the book.
   The existing **Next issue** button also includes accepted items needing
   attention, while Space visits pending items only. These shortcuts do not
   apply while editing page text.
   To make a broader correction, choose **Edit page**, edit the displayed
   Markdown, and choose **Save** or **Cancel**. For example, delete the
   hyphen in a split word to join it. Existing suggestions affected by the
   edit are marked superseded and no longer counted; unrelated decisions are
   kept. Editing does not generate new spelling suggestions. **Undo page
   edit** reverses the most recent saved edit on that page, including its
   superseded suggestions; it can be repeated after reopening the project.
   The original OCR is preserved. If the page changes elsewhere during an
   edit, saving reports a conflict and leaves the unsaved text available to
   copy before cancelling.
4. Later, use **Open project**. The dialog starts in the app's `projects`
   folder, where each project appears as a named `.scanproject` file. Select
   it directly, without navigating through workspace folders. Select
   **Process / retry pages** to resume unfinished or failed pages. Projects
   are not automatically reopened on launch.
5. Once all selected pages have been processed, use **Export** to save
   **Markdown (.md)**, **Word document (.docx)**, or **OpenDocument (.odt)**.
   The app warns about unresolved text/chapter items and book-preview warnings;
   choose whether to continue. Missing or failed pages always block export.

Each project folder contains `project.sqlite3` and an owned `source.pdf` or
`source.cbz`, plus a generated `book.md` after all selected pages have OCR.
ZIPs are copied as `source.cbz`; RAR/CBR archives and image folders
are converted into that archive using only their supported image files. Original files
can be moved or removed after import without breaking the project.
The database stores the project and source names, source type, page order and statuses, raw
Surya responses, Markdown, Marker layout, and review decisions.
At the top of **Review text**, use the page-boundary controls to choose
**Automatic**, **Continue paragraph**, or **Start new paragraph** for the
boundary before or after the selected page. Both adjacent pages must be
processed. The choice is saved immediately and can be changed from either
page; choose **Automatic** to undo it. The Automatic option shows whether
it will continue the paragraph, start a new one, or join a word. Hover over
the control for any related review warning. These choices affect assembled text,
not the original OCR or page text. The project
name is not book metadata: title, author, and other metadata are not yet
supported. Keep the whole workspace folder when backing up a project; the
small project file alone is not a backup.

### Project files

The app's `projects` folder holds lightweight JSON `.scanproject` files, not
copies of the book data. Filenames use filesystem-safe project names; duplicate
names receive numbered suffixes instead of overwriting another project.
Review changes continue to save directly to SQLite; there is no additional
manual Save step.

Each project file records its format version and the path to its workspace's
`project.sqlite3`. Paths are relative to the project file when on the same
drive, so moving the app folder with both `projects` and `workspaces` preserves
the links. If a workspace is moved separately, update the `database` path in
its project file. An absolute path is also supported. Missing databases or
invalid project files produce an explicit open error; the app does not create
an empty replacement database.

**Open project** accepts project files rather than database files. Delilah has
a `projects\Delilah.scanproject` entry for its existing workspace. Other older
database-only projects are not automatically registered.

There is no project completion or cleanup command. Once the app is closed, a
project folder can be removed manually, but doing so permanently deletes its
stored OCR and decisions. The original input and separately exported files are
not deleted. Deleting only a `.scanproject` file removes that opening shortcut,
not the workspace or its saved work.

### Saved book and export

`book.md` is a UTF-8 Markdown snapshot of the assembled reviewed text, including
accepted corrections, removals, chapter headings, and cross-page joins. It is
updated automatically when the final selected page completes and after saved
review, page-edit, undo, or chapter changes. Pending suggestions remain unapplied.
Opening an existing completed project creates or refreshes its Markdown copy.
The SQLite database and original transcription remain authoritative: edit through
the app, not directly in this generated file, which will be overwritten.

Book preview, the internal Markdown, and exports share the same assembly rules.
Accepted, placed chapter titles become Markdown H1 headings (`# Chapter title`).
If a whole title line at the chapter anchor matches the chapter-list title,
including an existing Markdown heading or emphasized title, it is promoted to H1
without duplicating it. Otherwise the list title is inserted at the anchor and
the original text is retained. Renaming a chapter changes the assembled heading,
not the original page text. Pending/unplaced/rejected chapters do not add headings;
existing OCR formatting is otherwise preserved.
Only genuine Setext heading underlines are consumed when promoting a title;
independent scene separators such as `---` remain in the assembled book.

MD export copies the current Markdown snapshot. DOCX and ODT convert it locally,
using real Heading 1 styles/outline levels for H1 headings and retaining supported
Markdown formatting such as italics, bold, lists, and paragraphs. Embedded image
fetching and access to external files are disabled during conversion; unsupported
image references or conversion warnings cause an explicit export error rather than
a document silently missing content. Review the exported document before further
conversion to EPUB; exact scan layout and typography are not reproduced.

The save dialog defaults to an `exports` subfolder in the current workspace.
Filenames default to the project name with the selected format's extension;
characters invalid in Windows filenames are replaced with underscores.
Unresolved-review warnings require explicit confirmation and are not inserted into
the book text. Export does not mark issues resolved or change review decisions.
Writes replace files only when successful; a failed conversion preserves an
existing export. If the generated Markdown cannot be updated, the app reports
that review changes were saved but the Markdown update failed; reopening the
project or retrying export rebuilds it from the database.
Failure to generate Markdown does not prevent opening a valid project for review.
The app reports the error so existing chapter conflicts or file-access problems
can be repaired. Preview/export still report unresolved assembly errors rather
than using an outdated Markdown snapshot.

### Input formats

- **PDF:** pages retain their original document numbers and order. The owned
  PDF is rendered at 200 DPI, one requested page at a time, for display and
  OCR; an existing text/OCR layer is not used as the transcription. Import
  does not render the whole book. Encrypted or unreadable PDFs are rejected.
- **CBZ / ZIP:** PNG, JPEG, and TIFF entries use natural filename ordering
  (for example, page2 before page10). Non-image entries are listed in preflight.
  Existing CBZ projects remain reopenable.
- **RAR / CBR:** single-volume RAR3 and RAR5 image archives use the same ordering
  and preflight, then convert to the project's internal CBZ. Encrypted,
  multipart, and linked entries are rejected. Archive comments are ignored.
  Solid archives are supported but may import slowly because extracting each
  page can require decoding earlier data again.
- **Image folder:** PNG, JPEG, and TIFF files directly inside the selected
  folder use the same natural ordering. Subfolders and non-image files are
  listed as ignored and are not copied; linked files are rejected.
- **Limits:** PDF and uncompressed archive/folder image inputs have a 4 GiB
  size limit, individual image files 100 MiB, and rendered/decoded pages
  100 million pixels. Unsafe paths, encrypted ZIP entries, and duplicate
  archive names are rejected. Unreadable images and PDF rendering errors
  become explicit page failures. Multi-frame images, including multi-page
  TIFFs, must first be split into separate files; they are not silently
  imported as only their first frame.

RAR/CBR import first looks for an installed RAR-capable **7-Zip** on PATH or in
the standard Windows installation folders. If none is found, the app downloads
the official [7-Zip 26.06 release](https://github.com/ip7z/7zip/releases/tag/26.06),
checks pinned SHA-256 hashes, and uses `7zr.exe` only to unpack the full portable
extractor. The installer is never executed; no administrator access or system
installation is needed. The tools and license remain inside `tools\7zip\26.06`
and are reused, with binary hashes checked before reuse. Automatic setup supports
Windows x64 and requires internet access on first use; subsequent imports work
offline. Download, integrity, and extraction failures are shown as import errors.
Import progress runs separately so the interface remains responsive.

The portable download retains `License.txt`, including 7-Zip's LGPL, BSD, and
unRAR restriction notices. Review the [upstream licensing terms](https://www.7-zip.org/license.txt)
before redistributing the app with downloaded tools.

### Chapters

The chapter list contains candidates from Marker's `SectionHeader` layout
blocks, with the original layout and block coordinates stored in the project.
Standalone numbers and headings beginning with a numbered "Chapter" are
accepted automatically when their position can be mapped to the transcription;
other headings are pending. These are heuristics, not proof: a section heading
or number need not be a chapter. Select an entry to navigate to its page, then
accept or reject it. Accepted, placed chapters are highlighted in the list and
at their positions in the reviewed page; the highlight does not change the
OCR text. Rejecting a chapter does not remove its text.

To add a break anywhere within a processed page, click immediately before the
first character of the chapter in the reviewed text and choose **Add at
cursor**. Enter a chapter title; it becomes an H1 in the assembled book but does
not modify the source page text.
To reposition a candidate, select it, click the desired location on its source
page, and choose **More > Place selected at cursor**. Use **More > Rename...**
to change only the title, without moving the break or changing its decision.
Accept a pending candidate after placing it. **More > Remove** deletes a list
entry; rejection is reversible. A
position that cannot be mapped safely is shown as unplaced and cannot be
accepted until placed. Positions inside a corrected word must instead be
placed before or after it.
Newly overlapping chapter-heading replacements are rejected before their changes
are committed, including when some pages have not yet been processed. Projects
with overlaps saved by older versions can still be opened; reject, remove, or
reposition the conflicting chapter entries to restore book generation.
An edit that hides a chapter anchor, or inserts text exactly at its anchor,
marks the chapter unplaced rather than guessing its position. Place it at a
different safely mapped position or undo the edit. Page-boundary joins are
also rechecked when edited text changes a boundary.

The book preview shows accepted chapter titles as H1 headings, using the same
Markdown as the saved book and exports without changing OCR text.
Pending and unplaced entries do not add chapter headings, and unplaced entries
that have not been rejected produce warnings. An accepted or pending chapter
at a page boundary prevents word joining there; an unplaced candidate
conservatively blocks joins on either side of its page until placed or rejected.

Marker layout and chapter candidates are stored when each page is processed.
Successful pages are not re-OCRed; spelling suggestions can be regenerated
from their saved OCR with **Recheck spelling**.

After all selected pages are processed, the **Book preview** tab displays the
assembled text and any warnings. It refreshes when selected and is unavailable
while processing is running. For a lowercase English word split with a hyphen at a page
boundary, the app automatically joins it when both fragments are absent from
the separate pyspellchecker dictionary but their combination is present. Other detected splits,
including capitalized and one-letter fragments, remain unjoined and are listed
for review. Existing completed projects are checked for those newly supported
boundaries when opened, without changing existing join decisions. Select a
page-boundary suggestion on either page to accept or reject the join; Undo
restores its automatic default.
Clear prose continuations across pages are also kept in the same paragraph,
using a space rather than an artificial blank line. This applies when the next
page starts lowercase and the previous paragraph ends in a letter, digit,
comma, or semicolon, allowing closing quotes/brackets. Dialogue also continues
when the previous page's last paragraph has an unclosed straight or curly double
quote and the next page's first paragraph contains its matching close. In this
case, sentence-ending punctuation and a capitalized continuation are allowed.
A fresh opening quote on the next page preserves the paragraph break, including
multi-paragraph speeches. Apostrophes are not treated as dialogue delimiters.
Chapter boundaries,
headings, lists, tables, code, explicit blank lines/hard breaks, and unresolved
hyphenated joins prevent this automatic paragraph continuation. Sentence-ending
punctuation and capitalized starts without this quotation evidence, and other
ambiguous boundaries, keep their paragraph breaks. These conservative rules are shared by preview, saved
Markdown, and exports; they do not edit the source pages. Where a saved Marker
layout can be matched confidently to the boundary text, the app also uses block
types, reading order, and bounding boxes to avoid joining across a nearby
non-prose block. Missing or unmatched layout does not itself force a join.
During new OCR, the app also looks for a clear first-line indent in the page
image. A detected indent is shown beside the boundary controls and prevents
automatic paragraph continuation when the first paragraph still matches the
saved OCR. Detection is conservative and may miss or misidentify an indent;
older processed pages are not analyzed automatically. An accepted word join
or a manual boundary decision retains its existing precedence.
Layout and text heuristics can be wrong, so inspect the scans.

Use the **Review text** boundary controls to override the automatic choice.
**Continue paragraph** joins ordinary text paragraphs with a space, while
**Start new paragraph** preserves a break. A chapter boundary, unresolved or
stale word join, or incompatible formatting prevents a forced continuation;
the app explains what needs review. A rejected word join can still be followed
by a space. An accepted word join joins the word without a space; choosing a new
paragraph instead takes precedence and reports a warning. A manual continuation
can override the automatic layout check and explicit edge blank lines, so use it
only after checking the scan. If text near either edge changes, the saved
decision becomes stale, is not applied, and a warning asks you to choose again.
If a later chapter or word decision blocks continuation, the app reports it.
Re-export existing documents to apply the new assembly.
These dictionary checks are heuristics, not proof: inspect joins against the
scans. If a later correction changes the boundary, the join is marked stale
and is not applied. Unsupported or incomplete possible breaks are reported in
the preview but do not yet have review items; formatted and non-ASCII word
fragments are not automatically joined. Apart from the check when opening an
existing project, only boundaries involving a newly processed page are
evaluated.

Supported images are PNG, JPEG, and TIFF. The preflight rejects encrypted
entries, unsafe or duplicate paths, and oversized archives; unreadable images
are reported as page failures during processing. A Surya response reaching its
output token limit is considered failed rather than silently accepted as complete.
The tested VLM setup took about 49-60 seconds per page on three sample pages;
this is not a formal accuracy measurement. Blank pages may produce empty text;
check the source when reviewing.

The original transcription and raw Surya responses are retained. Automatic
removal is applied during processing; successful pages and their decisions are
not reprocessed.

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The GUI integration tests use `test_inputs\galaxy-sample.cbz`, rendered from
pages 1-6 of the public-domain
[Galaxy Novel No. 42 PDF](https://archive.org/download/galaxy_novel_number_42_the_sex_war/galaxy_novel_number_42_the_sex_war.pdf).
archive.org requires sign-in to download it. Save the PDF in `test_inputs`,
then run `.\.venv\Scripts\python.exe tests\make_galaxy_sample.py` to verify
its checksum and create the sample. They use fake OCR
results to exercise review without loading the model; they do not measure OCR
quality. Additional tests generate small PDFs, ZIPs, and image folders under
the project folder and verify import, selected page numbers, review, and
reopening without the original inputs. A separate import/reopen smoke test with the project-local
`Delilah.cbz` found 189 image pages; that test did not run OCR. The earlier
Marker OCR tests and timings are described in [PROJECT_OUTLINE.md](PROJECT_OUTLINE.md).
Export tests generate local projects, check automatic Markdown updates and review
gates, and inspect actual DOCX/ODT XML for headings, Unicode, italics, and bold.
Project-file tests cover duplicate names, invalid/missing targets, moving the
app folder, and write failures without changing the saved book data.

## Development

See the [developer guide](DEVELOPMENT.md) for text-coordinate conventions,
reversible editing and undo relationships, database upgrades, transaction
boundaries, and generated-Markdown failure/recovery behavior.
