import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import core
from book_document import (
    Block, BookText, PageMarker, Review, SourceSpan, TextRun, create_document, load_document, move_history,
    insert_scene_break, remove_scene_break, replace_text, save_document, set_block_alignment,
    set_block_kind, set_dictionary, set_review_decision, set_style,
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
        self.assertEqual(edited.runs[1].origin, "inserted")
        self.assertEqual(edited.runs[1].sources, ())
        self.assertEqual(edited.markers[1], PageMarker(2, 2, True))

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

    def test_old_history_upgrades_when_replayed(self):
        book = BookText((TextRun("word"),), (PageMarker(1, 0),),
                        (Block("p", "paragraph", 0, 4),),
                        (Review("s", "spelling", "pending", "word", "ward",
                                (SourceSpan(1, 0, 4),), 0, 4),))
        changed = set_review_decision(book, "s", "accepted")
        with closing(sqlite3.connect(":memory:")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            create_document(db, book)
            save_document(db, 0, changed)
            content = json.loads(db.execute("SELECT content FROM book_document").fetchone()[0])
            patches = json.loads(db.execute("SELECT change FROM book_document_history").fetchone()[0])
            for block in content["blocks"]:
                block.pop("sources")
                block.pop("protected")
            for review in content["reviews"]:
                review.pop("details")
            for key, fields in (("blocks", ("sources", "protected")), ("reviews", ("details",))):
                for side in ("before", "after"):
                    for item in patches[key][side]:
                        for field in fields:
                            item.pop(field)
            db.execute("UPDATE book_document SET version = 1, content = ?", (json.dumps(content),))
            db.execute("UPDATE book_document_history SET change = ?", (json.dumps(patches),))
            self.assertEqual(move_history(db, 1, undo=True), (book, 2))
            self.assertEqual(db.execute("SELECT version FROM book_document").fetchone()[0], 3)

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


if __name__ == "__main__":
    unittest.main()
