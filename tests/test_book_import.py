import io
import sqlite3
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from contextlib import closing
from dataclasses import replace
from itertools import accumulate
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import book_import
import core
import epub_export
import worker
from book_document import (
    Block, BookText, PageMarker, Review, SourceSpan, TextRun, load_document, replace_text,
    resolve_as_literal, save_document, set_block_kind,
    paragraph_boundary_range, set_chapter_decision, set_join_decision, set_paragraph_decision,
    set_removal_decision, set_review_decision, set_style,
)
from book_import import (
    UNCLASSIFIED_HEADING, _assemble, _Piece, _Renderer, _slice, build_initial_document,
    classify_protected_heading, initialize_project,
)
from book_spellcheck import recheck_book
from publication_metadata import PublicationMetadata
from project_worker_lock import project_worker_lock


def project_db(*texts):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE pages (
            number INTEGER PRIMARY KEY, entry TEXT NOT NULL, status TEXT NOT NULL,
            raw_text TEXT, raw_response TEXT, error TEXT
        );
        CREATE TABLE suggestions (
            id INTEGER PRIMARY KEY, page_number INTEGER NOT NULL, start INTEGER NOT NULL,
            end INTEGER NOT NULL, original TEXT NOT NULL, replacement TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
        );
    """)
    core.ensure_join_table(db)
    core.ensure_chapter_tables(db)
    core.ensure_spelling_tables(db)
    core.ensure_page_edit_tables(db)
    db.executemany("INSERT INTO pages VALUES (?, ?, 'complete', ?, NULL, NULL)",
                   [(index, str(index), text) for index, text in enumerate(texts, 1)])
    db.commit()
    return db


def legacy_heading_book(raw, following=""):
    source = SourceSpan(1, 0, len(raw))
    runs = [TextRun(raw, origin="ocr", sources=(source,), exact_source=True)]
    markers = [PageMarker(1, 0)]
    blocks = [Block("block-1", "paragraph", 0, len(raw), protected=True, sources=(source,))]
    if following:
        runs.extend((TextRun("\n\n"), TextRun(following)))
        markers.append(PageMarker(2, len(raw) + 2))
        blocks.append(Block("block-2", "paragraph", len(raw) + 2, len(raw) + 2 + len(following)))
    issue = Review("unsupported-1", "unsupported", "pending", raw, None, (source,), 0, len(raw),
                   details=(("reason", UNCLASSIFIED_HEADING),))
    return BookText(tuple(runs), tuple(markers), tuple(blocks), (issue,))


class BookImportTests(unittest.TestCase):
    def test_indexed_slices_preserve_exact_and_corrected_source_spans(self):
        pieces = [
            _Piece("abcd", "ocr", (SourceSpan(1, 0, 4),), True),
            _Piece("", "inserted"),
            _Piece("XY", "corrected", (SourceSpan(1, 4, 7),)),
            _Piece("efgh", "ocr", (SourceSpan(2, 10, 14),), True),
        ]
        ends = list(accumulate(len(piece.text) for piece in pieces))
        for start, end in ((0, 0), (0, 4), (2, 8), (4, 6), (6, 10), (9, 20), (10, 10)):
            with self.subTest(start=start, end=end):
                self.assertEqual(_slice(pieces, start, end, ends), _slice(pieces, start, end))
        self.assertEqual(_slice(pieces, 2, 8, ends), [
            _Piece("cd", "ocr", (SourceSpan(1, 2, 4),), True),
            _Piece("XY", "corrected", (SourceSpan(1, 4, 7),)),
            _Piece("ef", "ocr", (SourceSpan(2, 10, 12),), True),
        ])

    def test_render_uses_bounded_piece_lookups_and_keeps_source_mapping(self):
        class CountingPieces(list):
            def __init__(self, values):
                super().__init__(values)
                self.reads = 0

            def __iter__(self):
                for piece in super().__iter__():
                    self.reads += 1
                    yield piece

            def __getitem__(self, index):
                self.reads += 1
                return super().__getitem__(index)

        count = 800
        text = "A paragraph.\n\n"
        pieces = CountingPieces(_Piece(text, "ocr", (SourceSpan(i + 1, 0, len(text)),), True)
                                for i in range(count))
        renderer = _Renderer(pieces)
        runs, blocks, issues = renderer.render()
        self.assertEqual(len(blocks), count)
        self.assertFalse(issues)
        self.assertEqual("".join(run.text for run in runs), "\n\n".join(["A paragraph."] * count))
        for run in runs:
            if run.exact_source:
                self.assertEqual(run.text, text[run.sources[0].start:run.sources[0].end])
        self.assertLess(pieces.reads, count * 12)

    def test_renderer_maps_formatted_text_across_source_pieces(self):
        pieces = [
            _Piece("### **Al", "ocr", (SourceSpan(1, 0, 8),), True),
            _Piece("", "inserted"),
            _Piece("pha** and ", "ocr", (SourceSpan(2, 12, 22),), True),
            _Piece("wrd", "corrected", (SourceSpan(2, 22, 27),)),
            _Piece(".\n\n", "inserted"),
            _Piece("Tail", "ocr", (SourceSpan(3, 0, 4),), True),
        ]
        renderer = _Renderer(pieces)
        runs, blocks, issues = renderer.render()
        self.assertFalse(issues)
        self.assertEqual("".join(run.text for run in runs), "Alpha and wrd.\n\nTail")
        self.assertEqual([block.kind for block in blocks], ["heading3", "paragraph"])
        self.assertEqual([(run.text, run.sources) for run in runs if run.bold], [
            ("Al", (SourceSpan(1, 6, 8),)), ("pha", (SourceSpan(2, 12, 15),)),
        ])
        self.assertEqual(next(run for run in runs if run.text == "wrd").sources, (SourceSpan(2, 22, 27),))
        self.assertTrue(all(position is not None for position in renderer.positions))

    def test_assembly_trims_fragmented_sources_and_preserves_page_marker(self):
        first, second = "The rain-  \t", "  bow fell."
        with closing(project_db(first, second)) as db:
            db.execute("INSERT INTO suggestions VALUES (1, 1, 9, 12, ?, ?, 'accepted', 0)",
                       (first[9:12], " \t"))
            db.execute("INSERT INTO page_joins VALUES (1, 2, 'rain', 'bow', 'accepted', 'accepted')")
            book, _ = build_initial_document(db)
            self.assertEqual(book.text, "The rainbow fell.")
            self.assertEqual(book.markers[1], PageMarker(2, 8, True))
            self.assertTrue(any(run.text == "The rain" and run.sources == (SourceSpan(1, 0, 8),)
                                for run in book.runs))
            self.assertTrue(any(run.text == "bow fell." and run.sources == (SourceSpan(2, 2, 11),)
                                for run in book.runs))

    def test_assembly_adjusts_markers_when_continuation_trims_empty_page(self):
        with closing(project_db("Alpha ", "  ", "  beta.")) as db:
            pages = db.execute("SELECT number, status, raw_text FROM pages ORDER BY number").fetchall()
            suggestions = {page["number"]: [] for page in pages}
            with patch.object(core, "resolve_paragraph_boundary", return_value=("continue", [])):
                pieces, markers, _ = _assemble(db, pages, suggestions)
            self.assertEqual("".join(piece.text for piece in pieces), "Alpha beta.")
            self.assertEqual(markers, [PageMarker(1, 0), PageMarker(2, 5, True), PageMarker(3, 6, True)])
            self.assertEqual(pieces[-1].sources, (SourceSpan(3, 2, 7),))

    def test_page_assembly_does_not_rescan_preceding_pieces(self):
        count = 150
        texts = [f"Page {number}." for number in range(count)]
        with closing(project_db(*texts)) as db:
            pages = db.execute("SELECT number, status, raw_text FROM pages ORDER BY number").fetchall()
            suggestions = {page["number"]: [] for page in pages}
            visits = 0
            original_text = book_import._text

            def counted_text(pieces):
                nonlocal visits
                visits += len(pieces)
                return original_text(pieces)

            with patch.object(book_import, "_text", side_effect=counted_text):
                pieces, markers, _ = _assemble(db, pages, suggestions)
            self.assertEqual(original_text(pieces), "\n\n".join(texts))
            self.assertEqual(len(markers), count)
            self.assertLess(visits, count * 6)

    def test_unclassified_ocr_headings_preserve_formatting_and_source(self):
        raw = "# Title\n\n### **The *temple* of Ashkelon**\n\nBody."
        with closing(project_db(raw)) as db:
            offset = raw.index("temple")
            db.execute("INSERT INTO suggestions VALUES (1, 1, ?, ?, 'temple', 'temples', 'pending', 0)",
                       (offset, offset + 6))
            book, _ = build_initial_document(db)
            self.assertEqual(book.text, "Title\n\nThe temple of Ashkelon\n\nBody.")
            self.assertEqual([block.kind for block in book.blocks], ["heading1", "heading3", "paragraph"])
            self.assertFalse(any(block.protected for block in book.blocks))
            temple = next(run for run in book.runs if run.text == "temple")
            self.assertTrue(temple.bold and temple.italic)
            self.assertEqual(raw[temple.sources[0].start:temple.sources[0].end], "temple")
            review = next(item for item in book.reviews if item.id == "suggestion-1")
            self.assertEqual(book.text[review.start:review.end], "temple")

    def test_formats_and_suggestions_keep_verified_source_positions(self):
        raw = "Header\n\nThis *very* wrng &amp; **bold** \\*star\\*."
        with closing(project_db(raw)) as db:
            offset = raw.index("wrng")
            db.execute("INSERT INTO suggestions VALUES (1, 1, 0, 8, ?, '', 'accepted', 0)", (raw[:8],))
            db.execute("INSERT INTO suggestions VALUES (2, 1, ?, ?, 'wrng', 'wrong', 'pending', 0)",
                       (offset, offset + 4))
            book, _ = build_initial_document(db)
            self.assertEqual(book.text, "This very wrng & bold *star*.")
            self.assertTrue(any(run.text == "very" and run.italic for run in book.runs))
            self.assertTrue(any(run.text == "bold" and run.bold for run in book.runs))
            for run in book.runs:
                if run.exact_source:
                    source = run.sources[0]
                    self.assertEqual(raw[source.start:source.end], run.text)
            word = next(review for review in book.reviews if review.id == "suggestion-2")
            self.assertEqual(book.text[word.start:word.end], "wrng")
            self.assertEqual(word.sources, (SourceSpan(1, offset, offset + 4),))
            removal = next(review for review in book.reviews if review.id == "suggestion-1")
            self.assertEqual((removal.kind, removal.status), ("removal", "accepted"))
            restored = set_removal_decision(book, removal.id, "rejected")
            self.assertTrue(restored.text.startswith("Header\n\n"))
            removed_again = set_removal_decision(restored, removal.id, "accepted")
            self.assertEqual(removed_again.text, book.text)
            self.assertEqual(db.execute("SELECT raw_text FROM pages").fetchone()[0], raw)

    def test_numbered_removal_can_be_restored_with_exact_source(self):
        for heading in ("2.\n\n", "2)\n\n"):
            with self.subTest(heading=heading), closing(project_db(heading + "Body text.")) as db:
                db.execute("INSERT INTO suggestions VALUES (1, 1, 0, ?, ?, '', 'accepted', 0)",
                           (len(heading), heading))
                book, _ = build_initial_document(db)
                self.assertEqual(book.text, "Body text.")
                restored = set_removal_decision(book, "suggestion-1", "rejected")
                self.assertEqual(restored.text, heading + "Body text.")
                self.assertEqual(restored.reviews[0].status, "rejected")
                self.assertTrue(restored.runs[0].exact_source)
                self.assertEqual(restored.runs[0].sources, (SourceSpan(1, 0, len(heading + "Body text.")),))
                self.assertEqual(restored.blocks[0].kind, "paragraph")
                removed_again = set_removal_decision(restored, "suggestion-1", "accepted")
                self.assertEqual(removed_again.text, book.text)
                self.assertEqual(removed_again.reviews[0].status, "accepted")

    def test_word_join_preserves_page_marker_inside_a_paragraph(self):
        with closing(project_db("The rain-", "bow came.")) as db:
            db.execute("INSERT INTO page_joins VALUES (1, 2, 'rain', 'bow', 'accepted', 'accepted')")
            book, _ = build_initial_document(db)
            self.assertEqual(book.text, "The rainbow came.")
            self.assertEqual(book.markers[1].position, 8)
            self.assertEqual(len(book.blocks), 1)
            self.assertEqual(next(review for review in book.reviews if review.kind == "join").status, "accepted")
            self.assertTrue(any(run.exact_source and run.sources[0].page == 2 for run in book.runs))

    def test_suggestion_changed_by_word_join_remains_unmapped(self):
        with closing(project_db("The rain-", "bow came.")) as db:
            db.execute("INSERT INTO page_joins VALUES (1, 2, 'rain', 'bow', 'accepted', 'accepted')")
            db.execute("INSERT INTO suggestions VALUES (1, 1, 4, 8, 'rain', 'reign', 'pending', 0)")
            book, _ = build_initial_document(db)
            suggestion = next(review for review in book.reviews if review.id == "suggestion-1")
            self.assertEqual(suggestion.status, "pending")
            self.assertIsNone(suggestion.start)
            with self.assertRaisesRegex(ValueError, "no longer matches"):
                set_review_decision(book, suggestion.id, "accepted")

    def test_formatted_word_join_and_paragraph_continuation(self):
        with closing(project_db("*rain-", "bow* came.")) as db:
            db.execute("INSERT INTO page_joins VALUES (1, 2, 'rain', 'bow', 'accepted', 'accepted')")
            book, _ = build_initial_document(db)
            self.assertEqual(book.text, "rainbow came.")
            self.assertEqual(book.markers[1].position, 4)
            self.assertTrue(all(run.italic for run in book.runs if "rain" in run.text or "bow" in run.text))
        with closing(project_db("The adventure", "continues now.")) as db:
            book, _ = build_initial_document(db)
            self.assertEqual(book.text, "The adventure continues now.")
            self.assertEqual(book.markers[1].position, len("The adventure "))
            self.assertEqual(len(book.blocks), 1)

    def test_initial_document_suggests_formatted_page_ending_word_join(self):
        with closing(project_db("The *Rain-*", "*bow* fell.")) as db:
            book, _ = build_initial_document(db)
            join, = (review for review in book.reviews if review.kind == "join")
            self.assertEqual((join.status, join.original, join.replacement), ("pending", "Rain-bow", "Rainbow"))
            joined = set_join_decision(book, join.id, "accepted")
            self.assertEqual(joined.text, "The Rainbow fell.")
            self.assertTrue(all(run.italic for run in joined.runs if "Rain" in run.text or "bow" in run.text))
            self.assertEqual(db.execute("SELECT count(*) FROM page_joins").fetchone()[0], 0)

    def test_join_decisions_preserve_both_pages_and_are_reversible(self):
        with closing(project_db("The rain-", "bow came.")) as db:
            db.execute("INSERT INTO page_joins VALUES (1, 2, 'rain', 'bow', 'pending', 'pending')")
            book, _ = build_initial_document(db)
            joined = set_join_decision(book, "join-1", "accepted")
            self.assertEqual(joined.text, "The rainbow came.")
            self.assertEqual(joined.markers[1].position, 8)
            rejected = set_join_decision(joined, "join-1", "rejected")
            self.assertEqual(rejected.text, book.text)
            self.assertEqual(rejected.markers[1].position, 11)
            self.assertEqual(set_join_decision(rejected, "join-1", "accepted").text, joined.text)

    def test_join_retains_formatting_and_refuses_stale_edits(self):
        with closing(project_db("The *rain-*", "*bow* fell.")) as db:
            db.execute("INSERT INTO page_joins VALUES (1, 2, 'rain', 'bow', 'pending', 'pending')")
            book, _ = build_initial_document(db)
            joined = set_join_decision(book, "join-1", "accepted")
            self.assertEqual(joined.text, "The rainbow fell.")
            self.assertTrue(all(run.italic for run in joined.runs if "rain" in run.text or "bow" in run.text))
            changed = replace_text(joined, 5, 6, "X")
            with self.assertRaisesRegex(ValueError, "unavailable"):
                set_join_decision(changed, "join-1", "rejected")

    def test_paragraph_warning_navigation_and_reversible_decisions(self):
        with closing(project_db("The *bright* path-", "continues **here**.")) as db:
            book, _ = build_initial_document(db)
            join = next(review for review in book.reviews if review.kind == "join")
            book = set_join_decision(book, join.id, "rejected")
            warning = next(review for review in book.reviews if review.kind == "boundary")
            start, end = paragraph_boundary_range(book, warning)
            self.assertEqual(book.text[start:end], "\n\n")
            continued = set_paragraph_decision(book, warning.id, "continue")
            self.assertEqual(continued.text, "The bright path- continues here.")
            self.assertTrue(any(run.text == "bright" and run.italic for run in continued.runs))
            self.assertTrue(any(run.text == "here" and run.bold for run in continued.runs))
            self.assertEqual(continued.markers[1].position, len("The bright path- "))
            decision = next(review for review in continued.reviews if review.id == warning.id)
            self.assertEqual((decision.status, decision.replacement), ("accepted", "continue"))
            separated = set_paragraph_decision(continued, warning.id, "separate")
            self.assertEqual(separated.text, book.text)
            self.assertEqual(len(separated.blocks), 2)
            self.assertEqual(separated.markers[1].position, book.markers[1].position)

    def test_boundary_word_warning_requires_join_decision_and_is_resolved_with_it(self):
        with closing(project_db("The rain-", "bow fell.")) as db:
            db.execute("INSERT INTO page_joins VALUES (1, 2, 'rain', 'bow', 'pending', 'pending')")
            book, _ = build_initial_document(db)
            warning = next(review for review in book.reviews if review.kind == "boundary")
            with self.assertRaisesRegex(ValueError, "word join"):
                set_paragraph_decision(book, warning.id, "continue")
            joined = set_join_decision(book, "join-1", "accepted")
            self.assertEqual(next(r for r in joined.reviews if r.id == warning.id).status, "accepted")
            old_warning = replace(joined, reviews=tuple(
                replace(review, status="pending") if review.id == warning.id else review
                for review in joined.reviews
            ))
            resolved = set_join_decision(old_warning, "join-1", "accepted")
            self.assertEqual(resolved.text, joined.text)
            self.assertEqual(next(r for r in resolved.reviews if r.id == warning.id).status, "accepted")
            rejected = set_join_decision(book, "join-1", "rejected")
            self.assertEqual(next(r for r in rejected.reviews if r.id == warning.id).status, "accepted")
            continued = set_paragraph_decision(rejected, warning.id, "continue")
            self.assertEqual(continued.text, "The rain- bow fell.")
            separated = set_paragraph_decision(continued, warning.id, "separate")
            self.assertEqual(separated.text, book.text)
            joined_again = set_join_decision(continued, "join-1", "accepted")
            self.assertEqual(joined_again.text, "The rainbow fell.")
            split_again = set_join_decision(joined_again, "join-1", "rejected")
            self.assertEqual(split_again.text, continued.text)
            self.assertEqual(next(r for r in split_again.reviews if r.id == warning.id).status, "accepted")

    def test_paragraph_boundary_refuses_edited_seams_and_structural_blocks(self):
        with closing(project_db("The path-", "continues.")) as db:
            book, _ = build_initial_document(db)
            join = next(review for review in book.reviews if review.kind == "join")
            book = set_join_decision(book, join.id, "rejected")
            warning = next(r for r in book.reviews if r.kind == "boundary")
            start, end = paragraph_boundary_range(book, warning)
            changed = replace_text(book, start, end, "unknown")
            with self.assertRaises(ValueError):
                set_paragraph_decision(changed, warning.id, "continue")
            heading = set_block_kind(book, book.blocks[1].id, "chapter")
            with self.assertRaisesRegex(ValueError, "ordinary"):
                set_paragraph_decision(heading, warning.id, "continue")
            protected = replace(book, blocks=tuple(
                replace(block, protected=True) if block.id == book.blocks[0].id else block
                for block in book.blocks
            ))
            with self.assertRaisesRegex(ValueError, "unprotected"):
                set_paragraph_decision(protected, warning.id, "continue")
            moved = replace(book, markers=(book.markers[0], replace(
                book.markers[1], position=book.markers[1].position + 2
            )))
            with self.assertRaisesRegex(ValueError, "unique source"):
                set_paragraph_decision(moved, warning.id, "continue")

    def test_accepted_chapter_and_unsupported_markup_are_preserved(self):
        with closing(project_db("CHAPTER ONE\n\nAn [unusual](https://example.test) link.")) as db:
            db.execute("INSERT INTO chapters VALUES (1, 1, 0, 'CHAPTER ONE', 'marker', "
                       "'accepted', 'accepted', 'heading-1')")
            book, _ = build_initial_document(db)
            self.assertEqual(book.blocks[0].kind, "chapter")
            chapter = next(review for review in book.reviews if review.kind == "chapter")
            self.assertEqual((chapter.start, chapter.end), (0, 11))
            self.assertEqual(book.text[:11], "CHAPTER ONE")
            protected = next(block for block in book.blocks if block.protected)
            self.assertIn("[unusual](https://example.test)", book.text[protected.start:protected.end])
            self.assertTrue(any(review.kind == "unsupported" for review in book.reviews))
            with self.assertRaisesRegex(ValueError, "protected"):
                replace_text(book, protected.start, protected.start + 1, "X")
            with self.assertRaisesRegex(ValueError, "protected"):
                set_style(book, protected.start, protected.end, bold=True)
            issue = next(review for review in book.reviews if review.kind == "unsupported")
            resolved = resolve_as_literal(book, issue.id)
            self.assertFalse(next(block for block in resolved.blocks if block.id == protected.id).protected)
            self.assertEqual(resolved.text, book.text)

    def test_chapter_candidate_changes_keep_title_and_validate_descendants(self):
        with closing(project_db("CHAPTER ONE\n\nDetails")) as db:
            db.execute("INSERT INTO chapters VALUES (1, 1, 0, 'CHAPTER ONE', 'marker', "
                       "'pending', 'pending', 'heading-1')")
            book, _ = build_initial_document(db)
            accepted = set_chapter_decision(book, "chapter-1", "accepted")
            self.assertEqual(accepted.blocks[0].kind, "chapter")
            self.assertEqual(accepted.text, book.text)
            rejected = set_chapter_decision(accepted, "chapter-1", "rejected")
            self.assertEqual(rejected.blocks[0].kind, "paragraph")
            with_section = set_block_kind(accepted, accepted.blocks[1].id, "section")
            with self.assertRaisesRegex(ValueError, "preceding chapter"):
                set_chapter_decision(with_section, "chapter-1", "rejected")

    def test_chapter_candidates_with_same_title_use_source_anchor(self):
        raw = "CHAPTER ONE\n\nText\n\nCHAPTER ONE"
        with closing(project_db(raw)) as db:
            db.execute("INSERT INTO chapters VALUES (1, 1, ?, 'CHAPTER ONE', 'marker', "
                       "'pending', 'pending', 'heading-1')", (raw.rfind("CHAPTER ONE"),))
            book, _ = build_initial_document(db)
            review = next(item for item in book.reviews if item.id == "chapter-1")
            self.assertEqual((review.start, review.end), (book.blocks[-1].start, book.blocks[-1].end))
            accepted = set_chapter_decision(book, review.id, "accepted")
            self.assertEqual(accepted.blocks[-1].kind, "chapter")
            self.assertEqual(accepted.blocks[0].kind, "paragraph")

    def test_incomplete_or_gapped_pages_are_rejected(self):
        with closing(project_db("First", "Second")) as db:
            db.execute("UPDATE pages SET status = 'failed' WHERE number = 2")
            with self.assertRaisesRegex(ValueError, "Complete all selected pages"):
                build_initial_document(db)
            db.execute("UPDATE pages SET status = 'complete', number = 3 WHERE number = 2")
            with self.assertRaisesRegex(ValueError, "missing page"):
                build_initial_document(db)

    def test_line_breaks_scene_breaks_and_unclassified_headings(self):
        with closing(project_db("First line\ncontinues  \nnew line.\n\n---\n\n# Unknown heading")) as db:
            book, _ = build_initial_document(db)
            self.assertEqual(book.text, "First line continues\nnew line.\n\n\n\nUnknown heading")
            self.assertEqual([block.kind for block in book.blocks], ["paragraph", "scene_break", "heading1"])
            self.assertFalse(book.blocks[-1].protected)
            self.assertTrue(book.blocks[1].sources)

    def test_heading_classification_rejects_unsupported_markup_and_invalid_hierarchy(self):
        book = legacy_heading_book("# `Not supported`")
        with self.assertRaisesRegex(ValueError, "cannot be converted safely"):
            classify_protected_heading(book, book.blocks[0].id, "part")
        self.assertTrue(book.blocks[0].protected)
        book = legacy_heading_book("# **Section**")
        with self.assertRaisesRegex(ValueError, "preceding chapter"):
            classify_protected_heading(book, book.blocks[0].id, "section")
        self.assertTrue(book.blocks[0].protected)

    def test_heading_classification_preserves_page_markers_and_exact_source(self):
        raw = "# **Part One**"
        book = legacy_heading_book(raw, "Next page.")
        changed = classify_protected_heading(book, book.blocks[0].id, "part")
        self.assertEqual(changed.text, "Part One\n\nNext page.")
        self.assertEqual(changed.markers[0].position, 0)
        self.assertEqual(changed.markers[1].position, len("Part One\n\n"))
        first = changed.runs[0]
        self.assertTrue(first.bold)
        self.assertTrue(first.exact_source)
        self.assertEqual(raw[first.sources[0].start:first.sources[0].end], first.text)

    def test_heading_levels_setext_and_literal_hash(self):
        raw = "\n\n".join(f"{'#' * n} Level {n}" for n in range(1, 7))
        raw += "\n\nSetext title\n===\n\nSetext subtitle\n---\n\n\\# literal"
        with closing(project_db(raw)) as db:
            book, _ = build_initial_document(db)
            self.assertEqual([block.kind for block in book.blocks],
                             [f"heading{n}" for n in range(1, 7)] + ["heading1", "heading2", "paragraph"])
            self.assertEqual(book.text.split("\n\n")[-3:], ["Setext title", "Setext subtitle", "# literal"])
            self.assertFalse(any(block.protected for block in book.blocks))

    def test_pending_chapter_candidate_can_restore_visual_heading(self):
        raw = "## CHAPTER ONE\n\nText."
        with closing(project_db(raw)) as db:
            db.execute("INSERT INTO chapters VALUES (1, 1, 3, 'CHAPTER ONE', 'marker', "
                       "'pending', 'pending', 'heading-1')")
            book, _ = build_initial_document(db)
            self.assertEqual(book.blocks[0].kind, "heading2")
            accepted = set_chapter_decision(book, "chapter-1", "accepted")
            self.assertEqual(accepted.blocks[0].kind, "chapter")
            rejected = set_chapter_decision(accepted, "chapter-1", "rejected")
            self.assertEqual(rejected.blocks[0].kind, "heading2")

    def test_unsupported_heading_markup_remains_protected(self):
        with closing(project_db("## A [link](https://example.test)")) as db:
            book, _ = build_initial_document(db)
            self.assertTrue(book.blocks[0].protected)
            self.assertTrue(any(review.kind == "unsupported" and review.status == "pending"
                                for review in book.reviews))

    def test_imported_heading_exports_with_formatting_without_creating_navigation(self):
        raw = "ONE\n\n### **The temple of Ashtaroth in Ashkelon**\n\nBody."
        with closing(project_db(raw)) as db, tempfile.TemporaryDirectory(dir=core.ROOT) as directory:
            db.execute("INSERT INTO chapters VALUES (1, 1, 0, 'ONE', 'marker', "
                       "'accepted', 'accepted', 'heading-1')")
            book, _ = build_initial_document(db)
            output = Path(directory) / "book.epub"
            epub_export.export_epub(book, PublicationMetadata(title="Book", language="en"), "test-id", output)
            with zipfile.ZipFile(output) as archive:
                ns = "{http://www.w3.org/1999/xhtml}"
                document = ET.fromstring(archive.read("EPUB/text/section-0001.xhtml"))
                heading = document.find(f".//{ns}h3")
                self.assertEqual(heading.find(f"{ns}strong").text, "The temple of Ashtaroth in Ashkelon")
                nav = ET.fromstring(archive.read("EPUB/nav.xhtml"))
                self.assertEqual([link.text for link in nav.findall(f".//{ns}a")], ["ONE"])

    def test_existing_spelling_decisions_and_quote_survive_import(self):
        raw = "> A *wrng* word."
        with closing(project_db(raw)) as db:
            start = raw.index("wrng")
            db.execute("INSERT INTO suggestions VALUES (1, 1, ?, ?, 'wrng', 'wrong', 'accepted', 0)",
                       (start, start + 4))
            book, _ = build_initial_document(db)
            self.assertEqual(book.text, "A wrong word.")
            self.assertEqual(book.blocks[0].kind, "quote")
            review = next(item for item in book.reviews if item.id == "suggestion-1")
            self.assertEqual(book.text[review.start:review.end], "wrong")
            reverted = set_review_decision(book, review.id, "rejected")
            self.assertEqual(reverted.text, "A wrng word.")
            self.assertTrue(any(run.text == "wrng" and run.italic for run in reverted.runs))

    def test_explicit_boundary_decision_and_evidence_survive_import(self):
        left, right = "An unfinished sentence", "continues here."
        with closing(project_db(left, right)) as db:
            db.execute("INSERT INTO paragraph_boundaries VALUES (1, 2, 'separate', ?, ?)", (left, right))
            book, _ = build_initial_document(db)
            self.assertEqual(book.text, left + "\n\n" + right)
            self.assertEqual(len(book.blocks), 2)
            review = next(item for item in book.reviews if item.id == "boundary-1")
            self.assertEqual(review.replacement, "separate")
            self.assertEqual(dict(review.details)["left_edge"], left)
            self.assertEqual(dict(review.details)["right_edge"], right)

    def test_unsupported_inline_markup_and_missing_replacement_remain_reviewable(self):
        raw = "Some `code` and quik."
        with closing(project_db(raw)) as db:
            start = raw.index("quik")
            db.execute("INSERT INTO suggestions VALUES (1, 1, ?, ?, 'quik', 'quik', 'pending', 1)",
                       (start, start + 4))
            book, _ = build_initial_document(db)
            self.assertEqual(book.text, raw)
            self.assertTrue(book.blocks[0].protected)
            issue = next(review for review in book.reviews if review.id == "suggestion-1")
            self.assertIsNone(issue.replacement)
            self.assertEqual(book.text[issue.start:issue.end], "quik")
            with self.assertRaisesRegex(ValueError, "no replacement"):
                set_review_decision(book, issue.id, "accepted")

    def test_unmapped_reference_definitions_and_nested_blocks_are_not_discarded(self):
        for raw in ("[ref]: https://example.test\n\nOrdinary text.",
                    "> - item\n", "First\0\n\nSecond"):
            with self.subTest(raw=raw), closing(project_db(raw)) as db:
                book, _ = build_initial_document(db)
                self.assertIn(raw.rstrip("\r\n"), book.text)
                self.assertTrue(any(block.protected for block in book.blocks))
                self.assertTrue(any(review.kind == "unsupported" for review in book.reviews))

    def test_unmapped_line_mid_book_protects_only_that_line(self):
        pages = ("Page one wrng text.", "First paragraph.\n\n[1]: Ibid.\n\nSecond paragraph with *italic*.",
                 "Para 0.\n\nPara 1 wrng.")
        with closing(project_db(*pages)) as db:
            book, _ = build_initial_document(db)
        self.assertEqual(book.text, "Page one wrng text.\n\nFirst paragraph.\n\n[1]: Ibid.\n\n"
                                    "Second paragraph with italic.\n\nPara 0.\n\nPara 1 wrng.")
        protected = [block for block in book.blocks if block.protected]
        self.assertEqual([book.text[block.start:block.end] for block in protected], ["[1]: Ibid."])
        self.assertEqual(protected[0].sources, (SourceSpan(2, 18, 28),))
        issues = [review for review in book.reviews if review.kind == "unsupported"]
        self.assertEqual([(issue.original, issue.start, issue.end) for issue in issues],
                         [("[1]: Ibid.", protected[0].start, protected[0].end)])
        self.assertEqual([(marker.page, book.text[marker.position:marker.position + 5])
                          for marker in book.markers], [(1, "Page "), (2, "First"), (3, "Para ")])
        italic = book.text.index("italic")
        self.assertTrue(any(run.italic and run.text == "italic" for run in book.runs))
        self.assertEqual(next(block for block in book.blocks if block.start <= italic < block.end).sources,
                         (SourceSpan(2, 30, 61),))
        edited = replace_text(book, 0, 4, "PAGE")
        self.assertTrue(edited.text.startswith("PAGE one"))
        edited = replace_text(edited, italic, italic + 6, "slanted")
        self.assertIn("with slanted.", edited.text)
        with self.assertRaises(ValueError):
            replace_text(book, protected[0].start, protected[0].start + 1, "(")
        literal = resolve_as_literal(book, issues[0].id)
        self.assertEqual(len(literal.blocks), len(book.blocks))
        self.assertTrue(any(run.italic for run in literal.runs))

        class Checker:
            def check(self, text):
                return [(index, index + 4, "wrng", "wrong")
                        for index in range(len(text)) if text[index:index + 4] == "wrng"]

        found = [review for review in recheck_book(book, Checker()).reviews if review.kind == "spelling"]
        self.assertEqual(sorted((review.sources for review in found), key=lambda sources: sources[0].page),
                         [(SourceSpan(1, 9, 13),), (SourceSpan(3, 16, 20),)])

    def test_carriage_return_line_endings_are_parsed_normally(self):
        with closing(project_db("# Title\r\n\r\nFirst \r\nline *x*\r\rLast\r\n", "Next\r\n")) as db:
            book, _ = build_initial_document(db)
        self.assertEqual(book.text, "Title\n\nFirst line x\n\nLast\n\nNext")
        self.assertFalse(any(block.protected for block in book.blocks))
        self.assertFalse(any(review.kind == "unsupported" for review in book.reviews))
        self.assertEqual([block.kind for block in book.blocks], ["heading1", "paragraph", "paragraph", "paragraph"])
        self.assertEqual([block.sources for block in book.blocks], [
            (SourceSpan(1, 0, 9),), (SourceSpan(1, 11, 28),), (SourceSpan(1, 29, 35),), (SourceSpan(2, 0, 6),),
        ])
        self.assertEqual([(marker.page, marker.position) for marker in book.markers],
                         [(1, 0), (2, book.text.index("Next"))])
        self.assertTrue(all(run.text != "\r" and "\r" not in run.text for run in book.runs))

    def test_unicode_line_separator_does_not_shift_block_offsets(self):
        with closing(project_db("First\u2028line\n\nSecond")) as db:
            book, _ = build_initial_document(db)
            self.assertEqual(book.text, "First\u2028line\n\nSecond")
            self.assertEqual(len(book.blocks), 2)


class ProjectInitializationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-book-init-")
        self.root = Path(self.temporary.name)
        self.workspaces = patch.object(core, "WORKSPACES", self.root / "workspaces")
        self.workspaces.start()
        source = self.root / "book.cbz"
        image = io.BytesIO()
        Image.new("RGB", (20, 20), "white").save(image, format="PNG")
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr("page.png", image.getvalue())
            archive.writestr("page2.png", image.getvalue())
        self.source = source

    def tearDown(self):
        self.workspaces.stop()
        self.temporary.cleanup()

    def project(self, *, whole_book, last=1):
        return core.create_project(self.source, core.inspect_source(self.source), 1, last,
                                   whole_book=whole_book)

    def complete(self, project, raw="A wrng word."):
        with core.connect(project) as db:
            db.execute("UPDATE pages SET status = 'complete', raw_text = ?, raw_response = ? WHERE number = 1",
                       (raw, "raw response"))
            start = raw.index("wrng")
            db.execute("INSERT INTO suggestions (page_number, start, end, original, replacement) "
                       "VALUES (1, ?, ?, 'wrng', 'wrong')", (start, start + 4))

    def test_initialization_is_atomic_and_never_rebuilds_saved_edits(self):
        project = self.project(whole_book=True)
        self.complete(project)
        original, revision = initialize_project(project)
        self.assertEqual((original.text, revision), ("A wrng word.", 0))
        changed = set_review_decision(original, original.reviews[0].id, "accepted")
        with core.connect(project) as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertEqual(save_document(db, revision, changed), 1)
        self.assertEqual(initialize_project(project), (changed, 1))
        with core.connect(project) as db:
            self.assertEqual(load_document(db), (changed, 1))
            self.assertEqual(db.execute("SELECT raw_text, raw_response FROM pages").fetchone()[:],
                             ("A wrng word.", "raw response"))
        with self.assertRaisesRegex(ValueError, "legacy editor"):
            core.set_decision(project, 1, "rejected")
        with self.assertRaisesRegex(ValueError, "legacy editor"):
            core.recheck_page_spelling(project, 1, lambda text: [])
        with self.assertRaisesRegex(ValueError, "legacy editor"):
            core.save_dictionary(project, ["word"])
        with self.assertRaisesRegex(ValueError, "legacy editor"):
            core.preview_book(project)

    def test_existing_projects_are_not_converted(self):
        project = self.project(whole_book=False)
        self.complete(project)
        before = (project / "project.sqlite3").read_bytes()
        with self.assertRaisesRegex(ValueError, "migration"):
            initialize_project(project)
        self.assertEqual((project / "project.sqlite3").read_bytes(), before)
        self.assertFalse((project / ".ocr-worker.lock").exists())

    def test_missing_last_selected_page_cannot_initialize(self):
        project = self.project(whole_book=True, last=2)
        with core.connect(project) as db:
            db.execute("UPDATE pages SET status = 'complete', raw_text = 'text'")
            db.execute("DELETE FROM pages WHERE number = 2")
        with self.assertRaisesRegex(ValueError, "selected page sequence"):
            initialize_project(project)
        with core.connect(project) as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'book_document'"
            ).fetchone())

    def test_selected_range_can_start_after_the_first_source_page(self):
        project = core.create_project(self.source, core.inspect_source(self.source), 2, 2, whole_book=True)
        with core.connect(project) as db:
            db.execute("UPDATE pages SET status = 'complete', raw_text = 'Selected page' WHERE number = 2")
        book, _ = initialize_project(project)
        self.assertEqual(book.text, "Selected page")
        self.assertEqual(book.markers[0].page, 2)
        self.assertEqual(book.runs[0].sources[0].page, 2)

    def test_incomplete_worker_and_failed_write_never_create_document(self):
        project = self.project(whole_book=True)
        with self.assertRaisesRegex(ValueError, "Complete all selected pages"):
            initialize_project(project)
        self.complete(project)
        with project_worker_lock(project):
            with self.assertRaisesRegex(RuntimeError, "worker is still running"):
                initialize_project(project)
            with (patch("worker.set_low_priority"), patch("sys.argv", ["worker.py", str(project)]),
                  self.assertRaisesRegex(RuntimeError, "worker is still running")):
                worker.main()

        def fail_after_schema(db, book):
            db.execute("CREATE TABLE book_document (id INTEGER)")
            raise RuntimeError("Simulated write failure")

        with patch("book_import.create_document", side_effect=fail_after_schema):
            with self.assertRaisesRegex(RuntimeError, "Simulated write failure"):
                initialize_project(project)
        with core.connect(project) as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'book_document'"
            ).fetchone())
        self.assertEqual(initialize_project(project)[0].text, "A wrng word.")
        with patch("worker.emit"), self.assertRaisesRegex(ValueError, "legacy editor"):
            worker.run_project(project, False)

    def test_protected_issues_survive_reopening(self):
        project = self.project(whole_book=True)
        self.complete(project, "A `special` wrng word.")
        book, _ = initialize_project(project)
        self.assertTrue(book.blocks[0].protected)
        with core.connect(project) as db:
            reopened, _ = load_document(db)
            self.assertEqual(reopened, book)
            self.assertEqual(db.execute("SELECT version FROM book_document").fetchone()[0], 3)
        with self.assertRaisesRegex(ValueError, "protected"):
            replace_text(reopened, 0, 1, "X")


if __name__ == "__main__":
    unittest.main()
