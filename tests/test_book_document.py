import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import core
from book_document import (
    Block, BookText, PageMarker, Review, SourceSpan, TextRun, create_document, ensure_history_format,
    load_document, move_history, paragraph_boundary_range,
    insert_scene_break, remove_scene_break, replace_text, save_document, set_block_alignment,
    set_block_kind, set_dictionary, set_removal_decision, set_review_decision, set_style,
)


class BookTextTests(unittest.TestCase):
    def test_partial_style_preserves_exact_source_ranges(self):
        book = BookText((TextRun("A bright word", origin="ocr",
                                 sources=(SourceSpan(1, 10, 23),), exact_source=True),),
                        (PageMarker(1, 0),))
        styled = set_style(book, 2, 8, italic=True, bold=True)
        self.assertEqual(styled.text, book.text)
        self.assertEqual([(r.text, r.bold, r.italic, r.sources) for r in styled.runs], [
            ("A ", False, False, (SourceSpan(1, 10, 12),)),
            ("bright", True, True, (SourceSpan(1, 12, 18),)),
            (" word", False, False, (SourceSpan(1, 18, 23),)),
        ])
        self.assertIs(set_style(styled, 2, 8, italic=True), styled)

    def test_paragraph_boundary_range_maps_each_page_boundary_of_a_multi_run_book(self):
        runs, markers, blocks, reviews, position = [], [], [], [], 0
        for page in range(1, 6):
            if page > 1:
                runs.append(TextRun("\n\n"))
                position += 2
                reviews.append(Review(f"b{page}", "boundary", "pending", f"Pages {page - 1}-{page}: x", None,
                                      (), None, None,
                                      details=(("left_page", str(page - 1)), ("right_page", str(page)))))
            markers.append(PageMarker(page, position))
            text = f"Page {page} text."
            runs.extend((TextRun(text[:4], origin="ocr", sources=(SourceSpan(page, 0, 4),)),
                         TextRun(text[4:], italic=True, origin="ocr", sources=(SourceSpan(page, 4, 20),))))
            blocks.append(Block(f"p{page}", "paragraph", position, position + len(text)))
            position += len(text)
        book = BookText(tuple(runs), tuple(markers), tuple(blocks), tuple(reviews))
        for review, block in zip(reviews, blocks[1:]):
            self.assertEqual(paragraph_boundary_range(book, review), (block.start - 2, block.start))

        # Typed text at the start of page 4 has no source, so only that boundary stops mapping.
        edited = replace_text(book, blocks[3].start, blocks[3].start, "Q")
        with self.assertRaisesRegex(ValueError, "unique source"):
            paragraph_boundary_range(edited, reviews[2])
        self.assertEqual(paragraph_boundary_range(edited, reviews[1]), (blocks[2].start - 2, blocks[2].start))
        self.assertEqual(paragraph_boundary_range(edited, reviews[3]), (blocks[4].start - 1, blocks[4].start + 1))
        with self.assertRaisesRegex(ValueError, "source pages are unavailable"):
            paragraph_boundary_range(replace(book, markers=book.markers[:2] + book.markers[3:]), reviews[2])

    def test_cross_page_replacement_keeps_provenance_and_marks_boundary_ambiguous(self):
        book = BookText((
            TextRun("rain", origin="ocr", sources=(SourceSpan(1, 4, 8),), exact_source=True),
            TextRun("bow", origin="ocr", sources=(SourceSpan(2, 0, 3),), exact_source=True),
        ), (PageMarker(1, 0), PageMarker(2, 4)))
        edited = replace_text(book, 2, 6, "xy")
        self.assertEqual(edited.text, "raxyw")
        self.assertEqual(edited.runs[1].origin, "corrected")
        self.assertEqual(edited.runs[1].sources, (SourceSpan(1, 6, 8), SourceSpan(2, 0, 2)))
        self.assertEqual(edited.markers[1], PageMarker(2, 2, True))
        self.assertEqual(book.text, "rainbow")

    def test_insert_at_boundary_is_not_falsely_attributed(self):
        book = BookText((TextRun("abcd"),), (PageMarker(1, 0), PageMarker(2, 2)))
        edited = replace_text(book, 2, 2, "X")
        self.assertEqual(edited.text, "abXcd")
        self.assertEqual([(run.text, run.origin, run.sources) for run in edited.runs],
                         [("abXcd", "inserted", ())])
        self.assertEqual(edited.markers[1], PageMarker(2, 2, True))

    def test_typing_keeps_runs_compact_without_attributing_typed_text_to_scan(self):
        book = BookText((TextRun("Hello world", origin="ocr", sources=(SourceSpan(1, 0, 11),),
                                 exact_source=True),), (PageMarker(1, 0),))
        edited = book
        for offset, char in enumerate("typed text"):
            edited = replace_text(edited, 5 + offset, 5 + offset, char)
        self.assertEqual([(run.text, run.origin, run.sources) for run in edited.runs], [
            ("Hello", "ocr", (SourceSpan(1, 0, 5),)),
            ("typed text", "inserted", ()),
            (" world", "ocr", (SourceSpan(1, 5, 11),)),
        ])
        for position in range(15, 5, -1):
            edited = replace_text(edited, position - 1, position, "")
        self.assertEqual(edited.runs, book.runs)
        italic = replace_text(replace_text(book, 5, 5, "a", italic=True), 6, 6, "b")
        self.assertEqual([(run.text, run.italic) for run in italic.runs],
                         [("Hello", False), ("a", True), ("b", False), (" world", False)])
        corrected = replace_text(book, 0, 5, "J")
        corrected = replace_text(replace_text(corrected, 1, 1, "ello"), 0, 0, "X")
        self.assertEqual([(run.text, run.origin) for run in corrected.runs],
                         [("X", "inserted"), ("J", "corrected"), ("ello", "inserted"), (" world", "ocr")])

    def test_run_merging_preserves_text_styles_provenance_reviews_and_history(self):
        import random
        from unittest import mock

        import book_document

        def characters(book):
            result = []
            for run in book.runs:
                for index, char in enumerate(run.text):
                    source = ((run.sources[0].page, run.sources[0].start + index)
                              if run.exact_source else run.sources)
                    result.append((char, run.bold, run.italic, run.origin, run.exact_source, source))
            return result

        start = BookText((
            TextRun("Alpha ", origin="ocr", sources=(SourceSpan(1, 0, 6),), exact_source=True),
            TextRun("wrng", origin="ocr", sources=(SourceSpan(1, 6, 10),), exact_source=True),
            TextRun(" x", origin="corrected", sources=(SourceSpan(1, 10, 12),)),
            TextRun("y", origin="corrected", sources=(SourceSpan(1, 10, 12),)),
            TextRun(" ", bold=True), TextRun("beta"), TextRun(" gamma"),
            TextRun(" delta", italic=True, origin="ocr", sources=(SourceSpan(2, 0, 6),), exact_source=True),
        ), (PageMarker(1, 0), PageMarker(2, 20)), (Block("p", "paragraph", 0, 30),), (
            Review("s", "spelling", "pending", "wrng", "wrong", (SourceSpan(1, 6, 10),), 6, 10),
            Review("h", "removal", "accepted", "Header", None, (SourceSpan(2, 0, 6),), 20, 20),
        ))
        for seed in range(25):
            generator = random.Random(seed)
            merged = plain = start
            history = [start]
            for _ in range(30):
                length = len(merged.text)
                left = generator.randint(0, length)
                right = min(length, left + generator.choice((0, 0, 1, 3)))
                if generator.random() < 0.25 and left < right:
                    bold = generator.random() < 0.5
                    operation = lambda book: set_style(book, left, right, bold=bold)
                else:
                    text = generator.choice(("", "a", "b", " ", "xy"))
                    style = {"bold": generator.random() < 0.3, "italic": generator.random() < 0.3}
                    operation = lambda book: replace_text(book, left, right, text, **style)
                try:
                    merged = operation(merged)
                except ValueError:
                    continue
                with mock.patch.object(book_document, "_join_runs", lambda a, b, c: a + b + c):
                    plain = operation(plain)
                with self.subTest(seed=seed):
                    self.assertEqual(merged.text, plain.text)
                    self.assertEqual(characters(merged), characters(plain))
                    self.assertEqual((merged.markers, merged.blocks, merged.reviews),
                                     (plain.markers, plain.blocks, plain.reviews))
                    self.assertLessEqual(len(merged.runs), len(plain.runs))
                if merged != history[-1]:
                    history.append(merged)
            header = next(review for review in merged.reviews if review.id == "h")
            if header.status == "accepted" and header.start is not None:
                restored = set_removal_decision(merged, "h", "rejected")
                with mock.patch.object(book_document, "_join_runs", lambda a, b, c: a + b + c):
                    restored_plain = set_removal_decision(plain, "h", "rejected")
                self.assertEqual(characters(restored), characters(restored_plain))
                self.assertEqual(restored.reviews, restored_plain.reviews)
                self.assertEqual(restored.text[header.start:header.start + 6], "Header")
            with closing(sqlite3.connect(":memory:")) as db, db:
                db.execute("BEGIN IMMEDIATE")
                create_document(db, start)
                for revision, book in enumerate(history[1:]):
                    save_document(db, revision, book)
                revision = len(history) - 1
                for expected in reversed(history[:-1]):
                    book, revision = move_history(db, revision, undo=True)
                    self.assertEqual(book, expected)
                for expected in history[1:]:
                    book, revision = move_history(db, revision, undo=False)
                    self.assertEqual(book, expected)

    def test_unicode_positions_and_invalid_ranges(self):
        book = BookText((TextRun("a😀b", origin="ocr", sources=(SourceSpan(1, 0, 3),),
                                 exact_source=True),), (PageMarker(1, 0),))
        self.assertEqual(replace_text(book, 1, 2, "!").text, "a!b")
        for start, end in ((-1, 1), (2, 1), (0, 4)):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                replace_text(book, start, end, "x")

    def test_persistent_history_reopen_undo_redo_and_branch(self):
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-book-document-") as directory:
            path = Path(directory) / "document.sqlite3"
            original = BookText((TextRun("hello"),), (PageMarker(1, 0),))
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                create_document(db, original)
            changed = replace_text(original, 1, 4, "i")
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                self.assertEqual(save_document(db, 0, changed), 1)
            with closing(sqlite3.connect(path)) as db, db:
                self.assertEqual(load_document(db), (changed, 1))
                db.execute("BEGIN IMMEDIATE")
                self.assertEqual(move_history(db, 1, undo=True), (original, 2))
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                self.assertEqual(move_history(db, 2, undo=False), (changed, 3))
                self.assertEqual(move_history(db, 3, undo=True), (original, 4))
                branch = set_style(original, 0, 5, italic=True)
                self.assertEqual(save_document(db, 4, branch), 5)
                with self.assertRaisesRegex(ValueError, "Nothing to redo"):
                    move_history(db, 5, undo=False)
            with closing(sqlite3.connect(path)) as db, db:
                self.assertEqual(load_document(db), (branch, 5))

    def test_conflicts_and_failed_transactions_preserve_saved_state(self):
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-book-document-") as directory:
            path = Path(directory) / "document.sqlite3"
            book = BookText((TextRun("hello"),), (PageMarker(1, 0),))
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                create_document(db, book)
            with closing(sqlite3.connect(path)) as db, db:
                with self.assertRaisesRegex(ValueError, "write transaction"):
                    save_document(db, 0, replace_text(book, 0, 1, "H"))
                db.execute("BEGIN IMMEDIATE")
                with self.assertRaisesRegex(ValueError, "changed while editing"):
                    save_document(db, 99, replace_text(book, 0, 1, "H"))
                self.assertEqual(load_document(db), (book, 0))
                self.assertEqual(save_document(db, 0, replace_text(book, 0, 1, "H")), 1)
                db.rollback()
            with closing(sqlite3.connect(path)) as db, db:
                self.assertEqual(load_document(db), (book, 0))
                db.execute("BEGIN IMMEDIATE")
                with self.assertRaisesRegex(ValueError, "Nothing to undo"):
                    move_history(db, 0, undo=True)

    def test_expected_book_checks_content_and_handles_noncanonical_json(self):
        book = BookText((TextRun("hello"),), (PageMarker(1, 0),))
        changed = replace_text(book, 0, 1, "H")
        with closing(sqlite3.connect(":memory:")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            create_document(db, book)
            wrong = replace_text(book, 0, 1, "X")
            with self.assertRaisesRegex(ValueError, "changed while editing"):
                save_document(db, 0, changed, expected_book=wrong)
            self.assertEqual(load_document(db), (book, 0))
            content = db.execute("SELECT content FROM book_document").fetchone()[0]
            db.execute("UPDATE book_document SET content = ?", (json.dumps(json.loads(content), indent=2),))
            self.assertEqual(save_document(db, 0, changed, expected_book=book), 1)
            self.assertEqual(move_history(db, 1, undo=True), (book, 2))

    def test_persistent_history_restores_source_spans_and_ambiguous_marker(self):
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-book-document-") as directory:
            path = Path(directory) / "document.sqlite3"
            original = BookText((
                TextRun("rain", origin="ocr", sources=(SourceSpan(1, 4, 8),), exact_source=True),
                TextRun("bow", origin="ocr", sources=(SourceSpan(2, 0, 3),), exact_source=True),
            ), (PageMarker(1, 0), PageMarker(2, 4)))
            edited = replace_text(original, 2, 6, "xy")
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                create_document(db, original)
                save_document(db, 0, edited)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                self.assertEqual(move_history(db, 1, undo=True), (original, 2))
                self.assertEqual(move_history(db, 2, undo=False), (edited, 3))

    def test_blocks_and_review_ranges_follow_text_edits(self):
        book = BookText((TextRun("Title\nbad word"),), (PageMarker(1, 0),), (
            Block("a", "chapter", 0, 5), Block("b", "section", 6, 14),
        ), (
            Review("r", "spelling", "pending", "bad", "good", (SourceSpan(1, 6, 9),), 6, 9),
        ))
        updated = replace_text(book, 0, 5, "New title")
        self.assertEqual([(b.start, b.end) for b in updated.blocks], [(0, 9), (10, 18)])
        self.assertEqual((updated.reviews[0].start, updated.reviews[0].end), (10, 13))
        stale = replace_text(updated, 10, 13, "good")
        self.assertEqual((stale.reviews[0].status, stale.reviews[0].previous_status,
                          stale.reviews[0].start), ("stale", "pending", None))
        joined = replace_text(book, 3, 8, "x")
        self.assertEqual(joined.text, "Titxd word")
        self.assertEqual([block.kind for block in joined.blocks], ["chapter"])
        with self.assertRaisesRegex(ValueError, "preceding chapter"):
            set_block_kind(book, "a", "paragraph")

    def test_removed_text_anchor_tracks_adjacent_edits_but_not_crossing_edits(self):
        book = BookText((TextRun("beforeafter"),), (PageMarker(1, 0),),
                        (Block("p", "paragraph", 0, 11),), (
                            Review("r", "removal", "accepted", "xxx", "", (SourceSpan(1, 6, 9),), 6, 6),
                        ))
        for start, end, text, position in (
                (6, 6, "XYZ", 6), (2, 2, "XY", 8), (8, 8, "XY", 6),
                (4, 6, "", 4), (4, 6, "Z", 5), (6, 8, "", 6)):
            with self.subTest(start=start, end=end, text=text):
                review = replace_text(book, start, end, text).reviews[0]
                self.assertEqual((review.status, review.start, review.end), ("accepted", position, position))
        crossed = replace_text(book, 5, 7, "Z").reviews[0]
        self.assertEqual((crossed.status, crossed.previous_status, crossed.start, crossed.end),
                         ("stale", "accepted", None, None))
        styled = set_style(book, 4, 8, bold=True)
        self.assertEqual(styled.reviews, book.reviews)

    def test_removed_footer_is_restored_before_inserted_unicode_text(self):
        book = BookText((
            TextRun("Body", origin="ocr", sources=(SourceSpan(1, 0, 4),), exact_source=True),
        ), (PageMarker(1, 0),), (Block("p", "paragraph", 0, 4),), (
            Review("r", "removal", "accepted", "\n\nFOOT", "", (SourceSpan(1, 4, 10),), 4, 4),
        ))
        edited = replace_text(book, 4, 4, "😀")
        restored = set_removal_decision(edited, "r", "rejected")
        self.assertEqual(restored.text, "Body\n\nFOOT😀")
        self.assertEqual(set_removal_decision(restored, "r", "accepted").text, edited.text)

    def test_heading_changes_preserve_title_and_validate_structure(self):
        book = BookText((TextRun("Title\nText"),), (PageMarker(1, 0),),
                        (Block("a", "paragraph", 0, 5), Block("b", "paragraph", 6, 10)))
        heading = set_block_kind(book, "a", "chapter")
        heading = set_block_alignment(heading, "a", centered=True)
        section = set_block_kind(heading, "b", "section")
        self.assertEqual(section.text, book.text)
        self.assertTrue(section.blocks[0].centered)
        with self.assertRaisesRegex(ValueError, "preceding chapter"):
            set_block_kind(section, "a", "paragraph")
        demoted = set_block_kind(heading, "a", "paragraph")
        self.assertEqual(demoted.text, "Title\nText")
        with self.assertRaisesRegex(ValueError, "outside blocks"):
            BookText((TextRun("lost text"),), (), (Block("x", "paragraph", 0, 4),))
        with self.assertRaisesRegex(ValueError, "Invalid book block"):
            Block("x", "scene_break", 0, 1)

    def test_block_and_review_history_restores_with_reopen(self):
        with tempfile.TemporaryDirectory(dir=core.ROOT, prefix="test-book-document-") as directory:
            path = Path(directory) / "document.sqlite3"
            original = BookText((TextRun("word"),), (PageMarker(1, 0),),
                                (Block("p", "paragraph", 0, 4),),
                                (Review("s", "spelling", "pending", "word", "ward",
                                        (SourceSpan(1, 0, 4),), 0, 4),))
            changed = set_review_decision(original, "s", "accepted")
            self.assertEqual(changed.text, "ward")
            self.assertEqual(changed.reviews[0].status, "accepted")
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                create_document(db, original)
                save_document(db, 0, changed)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                self.assertEqual(move_history(db, 1, undo=True), (original, 2))
                self.assertEqual(move_history(db, 2, undo=False), (changed, 3))
                heading = set_block_kind(changed, "p", "chapter")
                self.assertEqual(save_document(db, 3, heading), 4)
                self.assertEqual(move_history(db, 4, undo=True), (changed, 5))
                self.assertEqual(move_history(db, 5, undo=False), (heading, 6))

    def test_review_decisions_require_current_text_and_preserve_styles(self):
        book = BookText((TextRun("wrng", italic=True, origin="ocr",
                                 sources=(SourceSpan(1, 0, 4),), exact_source=True),),
                        (PageMarker(1, 0),), (Block("p", "paragraph", 0, 4),),
                        (Review("s", "spelling", "pending", "wrng", "wrong",
                                (SourceSpan(1, 0, 4),), 0, 4),))
        accepted = set_review_decision(book, "s", "accepted")
        self.assertEqual(accepted.text, "wrong")
        self.assertTrue(accepted.runs[0].italic)
        self.assertEqual(accepted.reviews[0].status, "accepted")
        restored = set_review_decision(accepted, "s", "rejected")
        self.assertEqual(restored.text, "wrng")
        self.assertTrue(restored.runs[0].italic)
        rejected = set_review_decision(book, "s", "rejected")
        self.assertEqual(rejected.text, "wrng")
        self.assertEqual(set_review_decision(rejected, "s", "accepted").text, "wrong")
        stale = replace_text(book, 0, 4, "other")
        with self.assertRaisesRegex(ValueError, "stale"):
            set_review_decision(stale, "s", "accepted")
        missing = BookText(book.runs, book.markers, book.blocks, (
            Review("s", "spelling", "pending", "wrng", None,
                   (SourceSpan(1, 0, 4),), 0, 4),))
        with self.assertRaisesRegex(ValueError, "no replacement"):
            set_review_decision(missing, "s", "accepted")
        deletion = BookText(book.runs, book.markers, book.blocks, (
            Review("s", "spelling", "pending", "wrng", "",
                   (SourceSpan(1, 0, 4),), 0, 4),))
        removed = set_review_decision(deletion, "s", "accepted")
        with self.assertRaisesRegex(ValueError, "Undo the deletion"):
            set_review_decision(removed, "s", "rejected")

    def test_adjacent_edits_and_formatting_invalidate_suggestion_context(self):
        book = BookText((TextRun("wrng word"),), (PageMarker(1, 0),),
                        (Block("p", "paragraph", 0, 9),),
                        (Review("s", "spelling", "pending", "wrng", "wrong",
                                (SourceSpan(1, 0, 4),), 0, 4),))
        joined = replace_text(book, 4, 5, "")
        self.assertEqual(joined.text, "wrngword")
        self.assertEqual(joined.reviews[0].status, "stale")
        formatted = set_style(book, 0, 4, italic=True)
        self.assertEqual(formatted.reviews[0].status, "stale")

    def test_adjacent_punctuation_preserves_spelling_suggestion(self):
        book = BookText((TextRun("A wrng word"),), (PageMarker(1, 0),),
                        (Block("p", "paragraph", 0, 11),),
                        (Review("s", "spelling", "pending", "wrng", "wrong", (), 2, 6),))
        cases = (
            (2, 2, "(", 3, 7, "A (wrong word"),
            (6, 6, "!", 2, 6, "A wrong! word"),
            (1, 2, " (", 3, 7, "A (wrong word"),
            (6, 7, ", ", 2, 6, "A wrong, word"),
            (6, 6, "'", 2, 6, "A wrong' word"),
        )
        for start, end, text, review_start, review_end, expected in cases:
            with self.subTest(start=start, end=end, text=text):
                edited = replace_text(book, start, end, text)
                self.assertEqual((edited.reviews[0].status, edited.reviews[0].start, edited.reviews[0].end),
                                 ("pending", review_start, review_end))
                self.assertEqual(set_review_decision(edited, "s", "accepted").text, expected)

    def test_adjacent_edits_that_extend_word_still_stale_suggestion(self):
        book = BookText((TextRun("A wrng word"),), (PageMarker(1, 0),),
                        (Block("p", "paragraph", 0, 11),),
                        (Review("s", "spelling", "pending", "wrng", "wrong", (), 2, 6),))
        for start, end, text in ((2, 2, "x"), (6, 6, "s"), (1, 2, ""),
                                 (6, 7, ""), (6, 6, "'s"), (6, 6, "\u0301")):
            with self.subTest(start=start, end=end, text=text):
                edited = replace_text(book, start, end, text)
                self.assertEqual((edited.reviews[0].status, edited.reviews[0].start), ("stale", None))
                with self.assertRaisesRegex(ValueError, "stale"):
                    set_review_decision(edited, "s", "accepted")

    def test_building_apostrophe_word_in_two_edits_stales_suggestion(self):
        book = BookText((TextRun("wrng word"),), (PageMarker(1, 0),),
                        (Block("p", "paragraph", 0, 9),),
                        (Review("s", "spelling", "pending", "wrng", "wrong", (), 0, 4),))
        quoted = replace_text(book, 4, 4, "\u2019")
        self.assertEqual(quoted.reviews[0].status, "pending")
        contracted = replace_text(quoted, 5, 5, "s")
        self.assertEqual(contracted.reviews[0].status, "stale")

    def test_adjacent_punctuation_preserves_accepted_decision(self):
        book = BookText((TextRun("wrng"),), (PageMarker(1, 0),),
                        (Block("p", "paragraph", 0, 4),),
                        (Review("s", "spelling", "pending", "wrng", "wrong", (), 0, 4),))
        accepted = set_review_decision(book, "s", "accepted")
        edited = replace_text(accepted, 5, 5, "!")
        self.assertEqual(edited.reviews[0].status, "accepted")
        self.assertEqual(set_review_decision(edited, "s", "rejected").text, "wrng!")

    def test_split_join_and_cross_page_edit_preserve_block_ids_and_anchors(self):
        book = BookText((
            TextRun("One", origin="ocr", sources=(SourceSpan(1, 0, 3),), exact_source=True),
            TextRun(" two", origin="ocr", sources=(SourceSpan(2, 0, 4),), exact_source=True),
        ), (PageMarker(1, 0), PageMarker(2, 3)), (Block("p", "paragraph", 0, 7),))
        split = replace_text(book, 3, 3, "\n\n")
        self.assertEqual(split.text, "One\n\n two")
        self.assertEqual([(b.start, b.end) for b in split.blocks], [(0, 3), (5, 9)])
        self.assertEqual(split.blocks[0].id, "p")
        self.assertNotEqual(split.blocks[1].id, "p")
        self.assertTrue(split.markers[1].ambiguous)
        joined = replace_text(split, 2, 7, "X")
        self.assertEqual(joined.text, "OnXwo")
        self.assertEqual(len(joined.blocks), 1)
        self.assertEqual(joined.blocks[0].id, "p")
        self.assertEqual(joined.runs[1].sources, (SourceSpan(1, 2, 3), SourceSpan(2, 0, 2)))
        self.assertTrue(joined.markers[1].ambiguous)

    def test_cross_block_edits_refuse_protected_content_and_invalid_hierarchy(self):
        book = BookText((TextRun("Title\n\nBody\n\nDetail"),), (PageMarker(1, 0),), (
            Block("a", "chapter", 0, 5), Block("b", "paragraph", 7, 11),
            Block("c", "section", 13, 19),
        ))
        with self.assertRaisesRegex(ValueError, "preceding chapter"):
            replace_text(book, 0, 7, "")
        protected = BookText(book.runs, book.markers, (
            book.blocks[0], Block("b", "paragraph", 7, 11, protected=True), book.blocks[2],
        ))
        with self.assertRaisesRegex(ValueError, "protected"):
            replace_text(protected, 4, 8, "")

    def test_inserting_a_paragraph_in_a_separator_preserves_protected_neighbors(self):
        source = (SourceSpan(1, 0, 3),)
        book = BookText((TextRun("One\n\nTwo"),),
                        (PageMarker(1, 0), PageMarker(2, 3), PageMarker(3, 5)),
                        (Block("a", "paragraph", 0, 3, protected=True, sources=source),
                         Block("b", "paragraph", 5, 8, protected=True, sources=source)),
                        (Review("r", "unsupported", "pending", "One", None, source, 0, 3),))
        edited = replace_text(book, 4, 4, "\nX\n")
        self.assertEqual(edited.text, "One\n\nX\n\nTwo")
        self.assertEqual(edited.blocks[0], book.blocks[0])
        self.assertEqual((edited.blocks[2].id, edited.blocks[2].protected, edited.blocks[2].sources),
                         ("b", True, source))
        self.assertEqual(edited.markers, (PageMarker(1, 0), PageMarker(2, 3), PageMarker(3, 8)))
        self.assertEqual(edited.reviews, book.reviews)
        for position, text in ((2, "X"), (3, "\n\nX"), (4, "X"), (5, "X\n\n")):
            with self.subTest(position=position), self.assertRaises(ValueError):
                replace_text(book, position, position, text)

    def test_inserting_a_paragraph_between_scene_breaks_preserves_both(self):
        book = BookText((TextRun("A\n\n\n\n\n\nB"),), (PageMarker(1, 0),), (
            Block("a", "paragraph", 0, 1), Block("s1", "scene_break", 3, 3),
            Block("s2", "scene_break", 5, 5), Block("b", "paragraph", 7, 8),
        ))
        edited = replace_text(book, 4, 4, "\nX\n")
        self.assertEqual(edited.text, "A\n\n\n\nX\n\n\n\nB")
        self.assertEqual([(block.id, block.start) for block in edited.blocks if block.kind == "scene_break"],
                         [("s1", 3), ("s2", 8)])

    def test_scene_break_is_structural_and_reversible(self):
        book = BookText((TextRun("FirstSecond"),), (PageMarker(1, 0),),
                        (Block("p", "paragraph", 0, 11),))
        with_scene = insert_scene_break(book, 5)
        scene = next(block for block in with_scene.blocks if block.kind == "scene_break")
        self.assertEqual(with_scene.text, "First\n\n\n\nSecond")
        self.assertEqual(remove_scene_break(with_scene, scene.id).text, "First\n\nSecond")
        with closing(sqlite3.connect(":memory:")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            create_document(db, book)
            save_document(db, 0, with_scene)
            self.assertEqual(move_history(db, 1, undo=True), (book, 2))
            self.assertEqual(move_history(db, 2, undo=False), (with_scene, 3))

    def test_project_dictionary_is_part_of_document_history(self):
        book = BookText((TextRun("word"),), (PageMarker(1, 0),), (Block("p", "paragraph", 0, 4),))
        changed = set_dictionary(book, ["Astra", "astra", "D'Arcy"])
        self.assertEqual(changed.dictionary, ("Astra", "D'Arcy"))
        with closing(sqlite3.connect(":memory:")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            create_document(db, book)
            save_document(db, 0, changed)
            edited = replace_text(changed, 0, 1, "W")
            self.assertEqual(edited.dictionary, changed.dictionary)
            self.assertEqual(move_history(db, 1, undo=True), (book, 2))
            self.assertEqual(move_history(db, 2, undo=False), (changed, 3))
        with self.assertRaisesRegex(ValueError, "single word"):
            set_dictionary(book, ["two words"])

    def test_legacy_history_is_cleared_without_changing_document(self):
        book = BookText((TextRun("word"),), (PageMarker(1, 0),),
                        (Block("p", "paragraph", 0, 4),),
                        (Review("s", "spelling", "pending", "word", "ward",
                                (SourceSpan(1, 0, 4),), 0, 4),))
        changed = set_review_decision(book, "s", "accepted")
        with closing(sqlite3.connect(":memory:")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            create_document(db, changed)
            content = json.loads(db.execute("SELECT content FROM book_document").fetchone()[0])
            for block in content["blocks"]:
                block.pop("sources")
                block.pop("protected")
            for review in content["reviews"]:
                review.pop("details")
            db.execute("DROP TABLE book_document")
            db.execute("""CREATE TABLE book_document (
                id INTEGER PRIMARY KEY, version INTEGER NOT NULL, revision INTEGER NOT NULL,
                history_cursor INTEGER NOT NULL, content TEXT NOT NULL
            )""")
            db.execute("INSERT INTO book_document VALUES (1, 1, 7, 1, ?)", (json.dumps(content),))
            db.execute("INSERT INTO book_document_history VALUES (1, ?)", ('{"legacy": true}',))
            ensure_history_format(db)
            ensure_history_format(db)
            self.assertEqual(load_document(db), (changed, 7))
            self.assertEqual(db.execute("SELECT count(*) FROM book_document_history").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT history_cursor FROM book_document").fetchone()[0], 0)
            with self.assertRaisesRegex(ValueError, "Nothing to undo"):
                move_history(db, 7, undo=True)
            self.assertEqual(save_document(db, 7, book), 8)
            self.assertEqual(move_history(db, 8, undo=True), (changed, 9))
            self.assertEqual(db.execute("SELECT version FROM book_document").fetchone()[0], 3)

    def test_history_stores_small_text_edits_without_copying_shifted_records(self):
        sizes = []
        for count in (100, 1500):
            text = "\n".join(["word"] * count)
            book = BookText(
                (TextRun(text),), tuple(PageMarker(i + 1, i * 5) for i in range(count)),
                tuple(Block(str(i), "paragraph", i * 5, i * 5 + 4) for i in range(count)),
                tuple(Review(str(i), "spelling", "pending", "word", "ward", (),
                             i * 5, i * 5 + 4) for i in range(count)),
            )
            edited = replace_text(book, 2, 2, "X")
            with self.subTest(count=count), closing(sqlite3.connect(":memory:")) as db, db:
                db.execute("BEGIN IMMEDIATE")
                create_document(db, book)
                save_document(db, 0, edited)
                change = db.execute("SELECT change FROM book_document_history").fetchone()[0]
                sizes.append(len(change.encode("utf-8")))
                self.assertEqual(move_history(db, 1, undo=True), (book, 2))
                self.assertEqual(move_history(db, 2, undo=False), (edited, 3))
        self.assertLess(max(sizes), 2500)
        self.assertLess(abs(sizes[1] - sizes[0]), 100)

    def test_history_restores_positions_inside_deleted_range(self):
        book = BookText((TextRun("abcdef"),),
                        (PageMarker(1, 0), PageMarker(2, 3), PageMarker(3, 5)),
                        (Block("p", "paragraph", 0, 6),),
                        (Review("r", "spelling", "pending", "cd", "xy", (), 2, 4),))
        edited = replace_text(book, 2, 5, "")
        with closing(sqlite3.connect(":memory:")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            create_document(db, book)
            save_document(db, 0, edited)
            self.assertEqual(move_history(db, 1, undo=True), (book, 2))
            self.assertEqual(move_history(db, 2, undo=False), (edited, 3))

    def test_history_rejects_changed_document_even_when_revision_matches(self):
        book = BookText((TextRun("hello"),), (PageMarker(1, 0),))
        changed = replace_text(book, 1, 2, "A")
        with closing(sqlite3.connect(":memory:")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            create_document(db, book)
            save_document(db, 0, changed)
            content = json.loads(db.execute("SELECT content FROM book_document").fetchone()[0])
            content["runs"][-1]["text"] = content["runs"][-1]["text"].replace("l", "X", 1)
            db.execute("UPDATE book_document SET content = ?", (json.dumps(content),))
            with self.assertRaisesRegex(ValueError, "history no longer matches"):
                move_history(db, 1, undo=True)
            self.assertEqual(db.execute("SELECT revision, history_cursor FROM book_document").fetchone(), (1, 1))

    def test_joined_line_breaks_become_real_paragraph_breaks(self):
        import book_exports

        def check(book, edits, expected_text, expected_blocks):
            edited = book
            for start, end, text in edits:
                edited = replace_text(edited, start, end, text)
            self.assertEqual(edited.text, expected_text)
            self.assertEqual([edited.text[b.start:b.end] for b in edited.blocks], expected_blocks)
            self.assertFalse(any("\n\n" in edited.text[b.start:b.end] for b in edited.blocks))
            self.assertEqual(edited.blocks[0].id, "intro")
            self.assertEqual(edited.blocks[1].id, "p")
            self.assertTrue(all(b.kind == "quote" and b.centered for b in edited.blocks[1:]))
            markdown = book_exports._markdown(edited)
            self.assertNotIn("<br /><br />", markdown)
            self.assertEqual(markdown.count("<blockquote>"), len(expected_blocks) - 1)
            with closing(sqlite3.connect(":memory:")) as db, db:
                db.execute("BEGIN IMMEDIATE")
                create_document(db, book)
                save_document(db, 0, edited)
                self.assertEqual(load_document(db), (edited, 1))
                self.assertEqual(move_history(db, 1, undo=True), (book, 2))
                self.assertEqual(move_history(db, 2, undo=False), (edited, 3))

        intro = Block("intro", "paragraph", 0, 5)
        with self.subTest("shift-enter twice"):
            book = BookText((TextRun("Intro\n\nThird Fourth"),), (PageMarker(1, 0),),
                            (intro, Block("p", "quote", 7, 19, centered=True)))
            check(book, [(12, 12, "\n"), (13, 13, "\n")],
                  "Intro\n\nThird\n\n Fourth", ["Intro", "Third", " Fourth"])
            check(book, [(12, 12, "\n"), (12, 12, "\n")],
                  "Intro\n\nThird\n\n Fourth", ["Intro", "Third", " Fourth"])
        with self.subTest("delete between line breaks"):
            book = BookText((TextRun("Intro\n\na\nb\nc"),), (PageMarker(1, 0),),
                            (intro, Block("p", "quote", 7, 12, centered=True)))
            check(book, [(9, 10, "")], "Intro\n\na\n\nc", ["Intro", "a", "c"])
        with self.subTest("line break before existing break"):
            book = BookText((TextRun("Intro\n\na\nb"),), (PageMarker(1, 0),),
                            (intro, Block("p", "quote", 7, 10, centered=True)))
            check(book, [(8, 8, "\n")], "Intro\n\na\n\nb", ["Intro", "a", "b"])

    def test_visual_heading_version_and_history_survive_reopening(self):
        book = BookText((TextRun("Title"),), (PageMarker(1, 0),), (Block("p", "paragraph", 0, 5),))
        heading = set_block_kind(book, "p", "heading4")
        with closing(sqlite3.connect(":memory:")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            create_document(db, book)
            self.assertEqual(db.execute("SELECT version FROM book_document").fetchone()[0], 3)
            self.assertEqual(save_document(db, 0, heading), 1)
            self.assertEqual(db.execute("SELECT version FROM book_document").fetchone()[0], 4)
            self.assertEqual(load_document(db), (heading, 1))
            self.assertEqual(move_history(db, 1, undo=True), (book, 2))
            self.assertEqual(db.execute("SELECT version FROM book_document").fetchone()[0], 4)
            self.assertEqual(move_history(db, 2, undo=False), (heading, 3))

    def test_save_and_history_reencode_only_changed_items_and_store_canonical_json(self):
        import book_document

        paragraphs = [f"Paragraph {i} with “quotes” and 😀." for i in range(60)]
        runs, blocks, start = [], [], 0
        for i, paragraph in enumerate(paragraphs):
            if i:
                runs.append(TextRun("\n\n"))
                start += 2
            runs.append(TextRun(paragraph, italic=i % 2 == 0, origin="ocr",
                                sources=(SourceSpan(1, 0, len(paragraph)),), exact_source=True))
            blocks.append(Block(f"b{i}", "paragraph", start, start + len(paragraph)))
            start += len(paragraph)
        book = BookText(tuple(runs), (PageMarker(1, 0), PageMarker(2, start - 5)), tuple(blocks), (
            Review("r1", "spelling", "pending", "quotes", "quote", (SourceSpan(1, 2, 8),), 20, 26,
                   details=(("note", "é"),)),
            Review("r2", "removal", "stale", "x", None, (), None, None),
        ), ("naïve",))
        first = replace_text(book, start - 3, start - 3, "ab")
        second = replace_text(first, start - 2, start - 2, "c")
        encode = book_document._JSON.encode

        def stored(db):
            return db.execute("SELECT content FROM book_document").fetchone()[0]

        with closing(sqlite3.connect(":memory:")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            create_document(db, book)
            self.assertEqual(save_document(db, 0, first, expected_book=book), 1)
            with patch.object(book_document._JSON, "encode", side_effect=encode) as counted:
                self.assertEqual(save_document(db, 1, second, expected_book=first), 2)
                self.assertLess(counted.call_count, 10)
                self.assertEqual(stored(db), json.dumps(book_document._encode(second), ensure_ascii=False))
                self.assertEqual(move_history(db, 2, undo=True, current=second), (first, 3))
                self.assertLess(counted.call_count, 20)
            self.assertEqual(stored(db), json.dumps(book_document._encode(first), ensure_ascii=False))
            # A caller copy that does not match the stored document is ignored.
            self.assertEqual(move_history(db, 3, undo=True, current=second), (book, 4))
            self.assertEqual(move_history(db, 4, undo=False), (first, 5))
            self.assertEqual(move_history(db, 5, undo=False, current=first), (second, 6))
            self.assertEqual(load_document(db), (second, 6))
            with self.assertRaisesRegex(ValueError, "changed while editing"):
                save_document(db, 6, book, expected_book=first)


if __name__ == "__main__":
    unittest.main()
