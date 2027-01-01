import unittest
from dataclasses import replace

from book_document import (
    Block, BookText, PageMarker, Review, SourceSpan, TextRun, replace_text, set_join_decision, set_removal_decision,
)
from book_spellcheck import recheck_book, recheck_issues


class Checker:
    def check(self, text):
        return [(index, index + 4, "wrng", "wrong")
                for index in range(len(text)) if text[index:index + 4] == "wrng"]


class SpellcheckTests(unittest.TestCase):
    def test_issue_recheck_revalidates_mapped_spelling_and_keeps_custom_correction(self):
        book = BookText((TextRun("wrng"),), (PageMarker(1, 0),), (Block("p", "paragraph", 0, 4),), (
            Review("spelling", "spelling", "pending", "wrng", "custom", (), 0, 4),
        ))
        checked = recheck_issues(book, Checker(), ())
        self.assertEqual(checked.reviews, book.reviews)

        class NoFindings:
            def check(self, text):
                return []

        self.assertEqual(recheck_issues(book, NoFindings(), ()).reviews, ())
        approved = replace(book, dictionary=("wrng",))
        self.assertEqual(recheck_issues(approved, NoFindings(), ()).reviews, book.reviews)

    def test_issue_recheck_remaps_chapters_and_replaces_unmapped_spelling(self):
        book = BookText((
            TextRun("wrng", origin="ocr", sources=(SourceSpan(1, 0, 4),), exact_source=True),
            TextRun("\n\n"),
            TextRun("Heading", origin="ocr", sources=(SourceSpan(1, 6, 13),), exact_source=True),
            TextRun("\n\n"),
            TextRun("`code`", origin="ocr", sources=(SourceSpan(1, 15, 21),), exact_source=True),
        ), (PageMarker(1, 0),), (
            Block("a", "paragraph", 0, 4, sources=(SourceSpan(1, 0, 4),)),
            Block("b", "heading1", 6, 13, sources=(SourceSpan(1, 6, 13),)),
            Block("c", "paragraph", 15, 21, protected=True, sources=(SourceSpan(1, 15, 21),)),
        ), (
            Review("old-spelling", "spelling", "stale", "wrng", "wrong", (), None, None, "pending"),
            Review("decision", "spelling", "stale", "gone", "fixed", (), None, None, "rejected"),
            Review("chapter-1", "chapter", "pending", "Heading", None, (SourceSpan(1, 6, 7),),
                   None, None, details=(("page", "1"), ("book_block_id", ""))),
        ))
        checked = recheck_issues(book, Checker(), ())
        chapter = next(review for review in checked.reviews if review.id == "chapter-1")
        self.assertEqual((chapter.start, chapter.end, dict(chapter.details)["book_block_id"]), (6, 13, "b"))
        self.assertEqual(dict(chapter.details)["original_block_kind"], "heading1")
        self.assertFalse(any(review.id == "old-spelling" for review in checked.reviews))
        spelling = next(review for review in checked.reviews if review.kind == "spelling"
                        and review.status == "pending")
        self.assertEqual((spelling.original, spelling.start, spelling.end), ("wrng", 0, 4))
        self.assertFalse(any(review.id == "decision" for review in checked.reviews))
        markup = next(review for review in checked.reviews if review.kind == "unsupported")
        self.assertEqual((markup.original, markup.start, markup.end), ("`code`", 15, 21))
        self.assertEqual((checked.runs, checked.blocks, checked.markers), (book.runs, book.blocks, book.markers))
        self.assertEqual(recheck_issues(checked, Checker(), ()), checked)

    def test_issue_recheck_regenerates_only_uniquely_mapped_chapter_evidence(self):
        text = "Heading\n\nOther"
        book = BookText((TextRun(text),), (PageMarker(1, 0),), (
            Block("a", "paragraph", 0, 7, sources=(SourceSpan(1, 0, 7),)),
            Block("b", "paragraph", 9, 14, sources=(SourceSpan(1, 9, 14),)),
        ))
        candidate = Review("chapter-1", "chapter", "pending", "Heading", None, (),
                           None, None, details=(("page", "1"),))
        checked = recheck_issues(book, Checker(), (candidate,))
        self.assertEqual([(r.id, r.start, r.end) for r in checked.reviews], [("chapter-1", 0, 7)])
        duplicate = replace(book, runs=(TextRun("Heading\n\nHeading"),), blocks=(
            book.blocks[0], Block("b", "paragraph", 9, 16, sources=(SourceSpan(1, 9, 16),)),
        ))
        self.assertEqual(recheck_issues(duplicate, Checker(), (candidate,)).reviews, ())

    def test_issue_recheck_recovers_removal_anchor_without_changing_decision(self):
        book = BookText((
            TextRun("before", origin="ocr", sources=(SourceSpan(1, 0, 6),), exact_source=True),
            TextRun("after", origin="ocr", sources=(SourceSpan(1, 9, 14),), exact_source=True),
        ), (PageMarker(1, 0),), (Block("p", "paragraph", 0, 11),), (
            Review("removal", "removal", "stale", "xxx", "", (SourceSpan(1, 6, 9),),
                   None, None, "accepted"),
        ))
        checked = recheck_issues(book, Checker(), ())
        self.assertEqual((checked.reviews[0].status, checked.reviews[0].start, checked.reviews[0].end),
                         ("accepted", 6, 6))
        self.assertEqual(checked.text, book.text)

    def test_issue_recheck_preserves_removed_text_anchor_before_inserted_text(self):
        book = BookText((
            TextRun("before", origin="ocr", sources=(SourceSpan(1, 0, 6),), exact_source=True),
            TextRun("after", origin="ocr", sources=(SourceSpan(1, 9, 14),), exact_source=True),
        ), (PageMarker(1, 0),), (Block("p", "paragraph", 0, 11),), (
            Review("removal", "removal", "accepted", "xxx", "", (SourceSpan(1, 6, 9),), 6, 6),
        ))
        edited = replace_text(book, 6, 6, "NEW")
        checked = recheck_issues(edited, Checker(), ())
        self.assertEqual(checked.reviews, edited.reviews)
        self.assertEqual(set_removal_decision(checked, "removal", "rejected").text, "beforexxxNEWafter")

    def test_issue_recheck_rediscovers_saved_removal_only_at_a_safe_anchor(self):
        book = BookText((
            TextRun("before", origin="ocr", sources=(SourceSpan(1, 0, 6),), exact_source=True),
            TextRun("after", origin="ocr", sources=(SourceSpan(1, 9, 14),), exact_source=True),
        ), (PageMarker(1, 0),), (Block("p", "paragraph", 0, 11),))
        candidate = Review("suggestion-1", "removal", "accepted", "xxx", "", (SourceSpan(1, 6, 9),),
                           None, None)
        checked = recheck_issues(book, Checker(), (candidate,))
        self.assertEqual((checked.reviews[0].status, checked.reviews[0].start), ("accepted", 6))
        self.assertEqual(recheck_issues(checked, Checker(), (candidate,)), checked)
        restored = replace(book, runs=(
            TextRun("beforexxxafter", origin="ocr", sources=(SourceSpan(1, 0, 14),), exact_source=True),
        ), blocks=(Block("p", "paragraph", 0, 14),))
        self.assertEqual(recheck_issues(restored, Checker(), (candidate,)).reviews, ())

    def test_issue_recheck_revalidates_joins_and_removes_unmapped_decisions(self):
        book = self.boundary_book()
        original = recheck_book(book, Checker())
        join, = (review for review in original.reviews if review.kind == "join")
        stale = replace(join, status="stale", start=None, end=None, previous_status="pending")
        decision = Review("decision", "removal", "stale", "old", "", (), None, None, "accepted")
        checked = recheck_issues(replace(book, reviews=(stale, decision)), Checker(), ())
        remapped = next(review for review in checked.reviews if review.id == stale.id)
        self.assertEqual((remapped.status, remapped.start, remapped.end), ("pending", join.start, join.end))
        self.assertFalse(any(review.id == decision.id for review in checked.reviews))
        self.assertEqual(checked.text, book.text)

    def test_issue_recheck_keeps_a_valid_mapped_join_without_a_page_marker(self):
        book = self.boundary_book()
        checked = recheck_book(book, Checker())
        join, = (review for review in checked.reviews if review.kind == "join")
        without_marker = replace(book, markers=(book.markers[0],), reviews=(join,))
        self.assertIn(join, recheck_issues(without_marker, Checker(), ()).reviews)

    def test_issue_recheck_only_restores_boundary_decision_matching_current_separator(self):
        book = self.boundary_book(separator=" ")
        boundary = Review("boundary", "boundary", "stale", "Pages 1-2: reviewed.", "continue",
                          (), None, None, "accepted", (("left_page", "1"), ("right_page", "2")))
        checked = recheck_issues(replace(book, reviews=(boundary,)), Checker(), ())
        restored = next(review for review in checked.reviews if review.id == boundary.id)
        self.assertEqual(restored.status, "accepted")
        self.assertEqual(checked.text[restored.start:restored.end], " ")
        changed = replace(boundary, replacement="separate")
        checked = recheck_issues(replace(book, reviews=(changed,)), Checker(), ())
        self.assertFalse(any(review.id == boundary.id for review in checked.reviews))

    def boundary_book(self, hyphen="-", right="bow fell.", separator="\n\n"):
        left = "The rain" + hyphen
        position = len(left) + len(separator)
        blocks = ((Block("left", "paragraph", 0, len(left)),
                   Block("right", "paragraph", position, position + len(right)))
                  if separator == "\n\n" else
                  (Block("one", "paragraph", 0, position + len(right)),))
        return BookText((
            TextRun(left, bold=True, origin="ocr", sources=(SourceSpan(1, 0, len(left)),), exact_source=True),
            TextRun(separator),
            TextRun(right, italic=True, origin="ocr", sources=(SourceSpan(2, 0, len(right)),),
                    exact_source=True),
        ), (PageMarker(1, 0), PageMarker(2, position)), blocks)

    def test_recheck_suggests_hyphen_variants_without_changing_text_or_styles(self):
        for hyphen in ("-", "\u00ad", "\u2010", "\u2011", "\u2012", "\u2013", "\u2014"):
            with self.subTest(hyphen=hyphen):
                book = self.boundary_book(hyphen)
                checked = recheck_book(book, Checker())
                join, = (r for r in checked.reviews if r.kind == "join")
                self.assertEqual((join.status, join.original, join.replacement),
                                 ("pending", "rain" + hyphen + "bow", "rainbow"))
                self.assertEqual(checked.text, book.text)
                self.assertEqual(checked.runs, book.runs)
                self.assertEqual(recheck_book(checked, Checker()), checked)
                joined = set_join_decision(checked, join.id, "accepted")
                self.assertEqual(joined.text, "The rainbow fell.")
                self.assertTrue(joined.runs[0].bold)
                self.assertTrue(joined.runs[-1].italic)
                split = set_join_decision(joined, join.id, "rejected")
                self.assertEqual(split.text, book.text)
                self.assertEqual(split.markers[1].position, book.markers[1].position)
                self.assertEqual(recheck_book(split, Checker()), split)

    def test_recheck_warns_instead_of_joining_across_heading_or_protected_markup(self):
        for kind, protected in (("chapter", False), ("paragraph", True)):
            with self.subTest(kind=kind, protected=protected):
                book = self.boundary_book()
                book = replace(book, blocks=(book.blocks[0], replace(
                    book.blocks[1], kind=kind, protected=protected
                )))
                checked = recheck_book(book, Checker())
                self.assertFalse(any(r.kind == "join" for r in checked.reviews))
                warning, = (r for r in checked.reviews if r.kind == "boundary")
                self.assertEqual(warning.status, "pending")
                self.assertEqual(checked.text, book.text)
                self.assertEqual(recheck_book(checked, Checker()), checked)

    def test_recheck_preserves_existing_join_and_paragraph_decisions(self):
        book = self.boundary_book()
        checked = recheck_book(book, Checker())
        join, = (review for review in checked.reviews if review.kind == "join")
        for status in ("accepted", "rejected", "pending", "stale"):
            with self.subTest(status=status):
                decided = (set_join_decision(checked, join.id, status)
                           if status in ("accepted", "rejected") else
                           replace(checked, reviews=(replace(join, status=status),)))
                self.assertEqual(recheck_book(decided, Checker()), decided)
        paragraph = Review("paragraph", "boundary", "accepted", "Pages 1-2: reviewed.",
                           "separate", (), None, None, details=(("left_page", "1"), ("right_page", "2")))
        decided = replace(book, reviews=(paragraph,))
        self.assertEqual(recheck_book(decided, Checker()), decided)

    def test_recheck_handles_unicode_fragments_and_no_separator(self):
        book = self.boundary_book(right="B\u00f6w fell.")
        # A page marker can also fall inside an existing paragraph.
        text = book.text.replace("-\n\n", "-")
        left, _, right = book.runs
        book = replace(book, runs=(left, right),
                       markers=(book.markers[0], replace(book.markers[1], position=len(left.text))),
                       blocks=(Block("one", "paragraph", 0, len(text)),))
        checked = recheck_book(book, Checker())
        join, = (review for review in checked.reviews if review.kind == "join")
        self.assertEqual(join.replacement, "rainB\u00f6w")
        joined = set_join_decision(checked, join.id, "accepted")
        self.assertEqual(joined.text, "The rainB\u00f6w fell.")
        self.assertEqual(set_join_decision(joined, join.id, "rejected").text, book.text)

    def test_recheck_suggests_join_inside_automatically_continued_paragraph(self):
        book = self.boundary_book("\u2014", separator=" ")
        checked = recheck_book(book, Checker())
        join, = (review for review in checked.reviews if review.kind == "join")
        joined = set_join_decision(checked, join.id, "accepted")
        self.assertEqual(joined.text, "The rainbow fell.")
        self.assertEqual(set_join_decision(joined, join.id, "rejected").text, book.text)

    def test_preserves_decisions_and_skips_protected_and_dictionary_entries(self):
        text = "wrng wrng\n\nwrng"
        book = BookText(
            (TextRun(text, origin="ocr", sources=(SourceSpan(1, 0, len(text)),), exact_source=True),),
            (PageMarker(1, 0),),
            (Block("one", "paragraph", 0, 9), Block("two", "paragraph", 11, 15, protected=True)),
            (Review("old", "spelling", "rejected", "wrng", "wrong",
                    (SourceSpan(1, 0, 4),), 0, 4),),
        )
        checked = recheck_book(book, Checker())
        self.assertEqual(len(checked.reviews), 2)
        self.assertEqual(checked.reviews[0], book.reviews[0])
        self.assertEqual(checked.reviews[1].sources, (SourceSpan(1, 5, 9),))
        self.assertEqual(recheck_book(checked, Checker()), checked)
        self.assertEqual(len(recheck_book(replace(book, dictionary=("wrng",)), Checker()).reviews), 1)

    def test_invalid_checker_output_is_rejected(self):
        class Invalid:
            def check(self, text):
                return [(0, 2, "wrong", "right")]
        book = BookText((TextRun("hello"),), (), (Block("one", "paragraph", 0, 5),))
        with self.assertRaisesRegex(ValueError, "invalid"):
            recheck_book(book, Invalid())

    def test_recheck_removes_only_obsolete_unmapped_spelling_issues(self):
        reviews = (
            Review("gone", "spelling", "pending", "typo", "type", (), None, None),
            Review("stale", "spelling", "stale", "deleted", "delete", (), None, None),
            Review("present", "spelling", "pending", "wrng", "wrong", (), None, None),
            Review("accepted", "spelling", "accepted", "old", "new", (), None, None),
            Review("rejected", "spelling", "rejected", "absent", "present", (), None, None),
            Review("warning", "boundary", "pending", "Missing boundary", None, (), None, None),
        )
        book = BookText((TextRun("wrng"),), (), (Block("one", "paragraph", 0, 4),), reviews)
        checked = recheck_book(book, Checker())
        self.assertEqual(checked.reviews[:-1], reviews[2:])
        self.assertEqual(checked.reviews[-1].original, "wrng")
        self.assertEqual((checked.reviews[-1].start, checked.reviews[-1].end), (0, 4))
        self.assertEqual(checked.text, book.text)
        self.assertEqual(recheck_book(checked, Checker()), checked)

    def test_recheck_replaces_unmapped_duplicate_with_matching_source_finding(self):
        source = (SourceSpan(1, 10, 14),)
        old = Review("old", "spelling", "pending", "wrng", "wrong", source, None, None)
        other_page = replace(old, id="other-page", sources=(SourceSpan(2, 10, 14),))
        no_source = replace(old, id="no-source", sources=())
        different_correction = replace(old, id="different", replacement="wring")
        book = BookText(
            (TextRun("wrng", origin="ocr", sources=source, exact_source=True),), (),
            (Block("one", "paragraph", 0, 4),), (old, other_page, no_source, different_correction),
        )
        checked = recheck_book(book, Checker())
        self.assertEqual(checked.reviews[:-1], (other_page, no_source, different_correction))
        self.assertEqual(checked.reviews[-1].sources, source)
        self.assertEqual((checked.reviews[-1].start, checked.reviews[-1].end), (0, 4))
        self.assertEqual(recheck_book(checked, Checker()), checked)

    def test_recheck_removes_old_duplicate_of_existing_mapped_issue(self):
        source = (SourceSpan(1, 0, 4),)
        old = Review("old", "spelling", "pending", "wrng", "wrong", source, None, None)
        mapped = replace(old, id="mapped", start=0, end=4)
        decided = replace(old, id="decided", status="rejected")
        book = BookText((TextRun("wrng"),), (), (Block("one", "paragraph", 0, 4),),
                        (old, mapped, decided))
        checked = recheck_book(book, Checker())
        self.assertEqual(checked.reviews, (mapped, decided))

    def test_recheck_keeps_unmapped_issue_when_source_match_is_ambiguous(self):
        source = (SourceSpan(1, 0, 4),)
        old = Review("old", "spelling", "pending", "wrng", "wrong", source, None, None)
        first = replace(old, id="first", start=0, end=4)
        second = replace(old, id="second", start=5, end=9)
        book = BookText((TextRun("wrng wrng"),), (), (Block("one", "paragraph", 0, 9),),
                        (old, first, second))
        self.assertEqual(recheck_book(book, Checker()), book)
