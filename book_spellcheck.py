"""Recheck spelling and missing word joins without overwriting review decisions."""

import sqlite3
import uuid
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import replace
from typing import Protocol

from book_document import (
    BookText, Review, SourceSpan, VISUAL_HEADINGS, WORD_JOIN_HYPHENS, boundary_pages, boundary_word_join,
    paragraph_boundary_range, remap_word_join, suggest_word_joins,
)
from book_import import _find_range, _find_removed_boundary, _source_index
from dictionary_utils import dictionary_key


class Checker(Protocol):
    def check(self, text: str) -> list[tuple[int, int, str, str | None]]: ...


def saved_ocr_candidates(db: sqlite3.Connection) -> tuple[Review, ...]:
    candidates = []
    for row in db.execute(
        "SELECT c.id, c.page_number, c.raw_offset, c.title, c.origin, c.default_status, c.block_id, "
        "p.status AS page_status, length(p.raw_text) AS raw_length "
        "FROM chapters c LEFT JOIN pages p ON p.number = c.page_number "
        "WHERE c.status = 'pending' ORDER BY c.id"
    ):
        offset = row["raw_offset"]
        if row["page_status"] != "complete" or row["raw_length"] is None:
            raise ValueError(f"Chapter candidate {row['id']} has no completed source page.")
        if offset is not None and not 0 <= offset < row["raw_length"]:
            raise ValueError(f"Chapter candidate {row['id']} has an invalid source offset.")
        source = (SourceSpan(row["page_number"], offset, offset + 1),) if offset is not None else ()
        candidates.append(Review(
            f"chapter-{row['id']}", "chapter", "pending", row["title"], None, source, None, None,
            details=(("page", str(row["page_number"])), ("origin", row["origin"]),
                     ("default_status", row["default_status"]), ("source_block_id", row["block_id"] or ""),
                     ("book_block_id", "")),
        ))
    for row in db.execute(
        "SELECT s.id, s.page_number, s.start, s.end, s.original, s.status, "
        "p.status AS page_status, p.raw_text FROM suggestions s "
        "LEFT JOIN pages p ON p.number = s.page_number "
        "WHERE s.replacement = '' AND s.no_replacement = 0 AND s.status IN ('accepted', 'rejected') "
        "ORDER BY s.id"
    ):
        raw = row["raw_text"]
        if (row["page_status"] != "complete" or raw is None or not 0 <= row["start"] < row["end"] <= len(raw)
                or raw[row["start"]:row["end"]] != row["original"]):
            raise ValueError(f"Removal suggestion {row['id']} has invalid source evidence.")
        candidates.append(Review(
            f"suggestion-{row['id']}", "removal", row["status"], row["original"], "",
            (SourceSpan(row["page_number"], row["start"], row["end"]),), None, None,
            details=(("page", str(row["page_number"])),),
        ))
    return tuple(candidates)


def recheck_issues(book: BookText, checker: Checker, evidence: tuple[Review, ...]) -> BookText:
    """Revalidate current issues against the edited book and saved OCR evidence."""
    text = book.text
    sources = _source_index(book)
    pages = {marker.page for marker in book.markers}
    approved = {dictionary_key(word) for word in book.dictionary}
    pending_spelling: dict[tuple[int, int, str], list[Review]] = {}
    block_starts = [block.start for block in book.blocks]

    def chapter_block(review: Review):
        details = dict(review.details)
        try:
            page = int(details["page"])
        except (KeyError, ValueError):
            return None
        prior = review.previous_status if review.status == "stale" else review.status
        kinds = ("chapter",) if prior == "accepted" else ("paragraph", *VISUAL_HEADINGS)
        anchor = review.sources[0] if len(review.sources) == 1 else None
        matches = [
            block for block in book.blocks
            if not block.protected and block.kind in kinds
            and " ".join(text[block.start:block.end].split()) == " ".join(review.original.split())
            and any(span.page == page and (anchor is None or
                                           span.start <= anchor.start < span.end)
                    for span in block.sources)
        ]
        return matches[0] if len(matches) == 1 else None

    def mapped_chapter(review: Review):
        details = dict(review.details)
        block = next((block for block in book.blocks
                      if block.id == details.get("book_block_id") and not block.protected
                      and review.start == block.start and review.end == block.end
                      and " ".join(text[block.start:block.end].split()) == " ".join(review.original.split())
                      and block.kind in (("chapter",) if review.status == "accepted"
                                         else ("paragraph", *VISUAL_HEADINGS))), None)
        if block is None:
            block = chapter_block(review)
        if block is None:
            return None
        details["book_block_id"] = block.id
        status = review.previous_status if review.status == "stale" else review.status
        if status not in ("pending", "accepted", "rejected"):
            status = "pending"
        if status != "accepted":
            if block.kind in VISUAL_HEADINGS:
                details["original_block_kind"] = block.kind
            else:
                details.pop("original_block_kind", None)
        return replace(review, status=status, start=block.start, end=block.end,
                       previous_status=None, details=tuple(details.items()))

    def protected_block(review: Review):
        matches = [
            block for block in book.blocks
            if block.protected and text[block.start:block.end] == review.original
            and (not review.sources or any(
                left.page == right.page and left.start < right.end and right.start < left.end
                for left in review.sources for right in block.sources
            ))
        ]
        return matches[0] if len(matches) == 1 else None

    def spellcheckable(review: Review) -> bool:
        if review.start is None or review.end is None:
            return False
        index = bisect_right(block_starts, review.start) - 1
        if index < 0:
            return False
        block = book.blocks[index]
        return (not block.protected and block.kind != "scene_break"
                and block.start <= review.start < review.end <= block.end)

    def join_current(review: Review) -> bool:
        if review.status not in ("pending", "accepted", "rejected") or review.start is None or review.end is None:
            return False
        details = dict(review.details)
        left, right = details.get("left_fragment"), details.get("right_fragment")
        hyphen, separator = details.get("hyphen", "-"), details.get("paragraph_separator", "\n\n")
        try:
            int(details["right_page"])
        except (KeyError, ValueError):
            return False
        if not left or not right or len(hyphen) != 1 or hyphen not in WORD_JOIN_HYPHENS \
                or separator not in ("", " ", "\n\n"):
            return False
        expected = left + right if review.status == "accepted" else left + hyphen + separator + right
        return text[review.start:review.end] == expected

    reviews = []
    for review in book.reviews:
        unresolved = (review.status == "pending" or
                      review.status == "stale" and review.previous_status not in ("accepted", "rejected"))
        if review.kind == "spelling" and (review.status == "stale" or review.start is None):
            continue
        if review.kind == "spelling" and review.status in ("accepted", "rejected"):
            expected = review.replacement if review.status == "accepted" else review.original
            if expected is None or text[review.start:review.end] != expected:
                continue
        if (review.kind == "spelling" and review.status == "pending"
                and review.start is not None and review.end is not None
                and dictionary_key(review.original) not in approved
                and spellcheckable(review)):
            pending_spelling.setdefault((review.start, review.end, review.original), []).append(review)
            continue
        if review.kind == "chapter":
            mapped = mapped_chapter(review)
            if mapped is not None:
                reviews.append(mapped)
            continue
        removal_current = (review.kind == "removal" and review.start is not None and review.end is not None
                           and review.status in ("accepted", "rejected")
                           and text[review.start:review.end] ==
                           ("" if review.status == "accepted" else review.original))
        if review.kind == "removal" and not removal_current:
            previous = review.previous_status if review.status == "stale" else review.status
            if previous == "accepted" and len(review.sources) == 1:
                point = _find_removed_boundary(book, review.sources[0])
                mapped = (point, point) if point is not None else None
            elif previous == "rejected" and len(review.sources) == 1:
                mapped = _find_range(text, sources, review.sources[0], review.original)
            else:
                mapped = None
            if mapped is not None:
                reviews.append(replace(review, status=previous, start=mapped[0], end=mapped[1],
                                       previous_status=None))
            continue
        if review.kind == "join":
            if join_current(review):
                reviews.append(review)
                continue
            previous = review.previous_status if review.status == "stale" else review.status
            mapped = remap_word_join(book, replace(review, previous_status=previous))
            if mapped is not None and ((unresolved and mapped.status == "pending")
                                       or (not unresolved and mapped.status == previous)):
                reviews.append(mapped)
            continue
        if review.kind == "boundary" and (unresolved or review.status == "stale"):
            try:
                left, right = boundary_pages(review)
            except ValueError:
                continue
            if left not in pages or right not in pages:
                continue
            if review.status == "stale":
                pending = replace(review, status="pending", start=None, end=None, previous_status=None)
                if review.previous_status == "accepted":
                    try:
                        start, end = paragraph_boundary_range(book, pending)
                        join = boundary_word_join(book, pending)
                    except ValueError:
                        continue
                    valid = ((review.replacement == "continue" and text[start:end] == " ")
                             or (review.replacement == "separate" and text[start:end] == "\n\n")
                             or (review.replacement == "word" and start == end
                                 and join is not None and join.status == "accepted"))
                    if not valid:
                        continue
                    review = replace(pending, status="accepted", start=start, end=end)
                else:
                    review = pending
        if review.kind == "unsupported" and (unresolved or review.status == "stale" or review.start is None):
            block = protected_block(review)
            if block is None:
                continue
            review = replace(review, status="pending", start=block.start, end=block.end, previous_status=None)
        reviews.append(review)

    present_ids = {review.id for review in reviews}
    chapter_blocks = {dict(review.details).get("book_block_id") for review in reviews
                      if review.kind == "chapter"}
    for candidate in evidence:
        if candidate.kind != "chapter" or candidate.id in present_ids or candidate.status != "pending":
            continue
        mapped = mapped_chapter(candidate)
        if mapped is not None and dict(mapped.details)["book_block_id"] not in chapter_blocks:
            reviews.append(mapped)
            present_ids.add(mapped.id)
            chapter_blocks.add(dict(mapped.details)["book_block_id"])

    removal_sources = {review.sources for review in reviews if review.kind == "removal" and review.sources}
    for candidate in evidence:
        if (candidate.kind != "removal" or candidate.id in present_ids or len(candidate.sources) != 1
                or candidate.sources in removal_sources):
            continue
        source = candidate.sources[0]
        if candidate.status == "accepted":
            source_present = any(left.page == source.page and left.start < source.end and source.start < left.end
                                 for run in book.runs for left in run.sources)
            point = None if source_present else _find_removed_boundary(book, source)
            mapped = (point, point) if point is not None else None
        elif candidate.status == "rejected":
            mapped = _find_range(text, sources, source, candidate.original)
        else:
            mapped = None
        if mapped is not None:
            reviews.append(replace(candidate, start=mapped[0], end=mapped[1]))
            present_ids.add(candidate.id)
            removal_sources.add(candidate.sources)

    protected_ranges = {(review.start, review.end) for review in reviews
                        if review.kind == "unsupported" and review.status == "pending"}
    for block in book.blocks:
        if block.protected and (block.start, block.end) not in protected_ranges:
            reviews.append(Review(f"recheck-unsupported-{uuid.uuid4()}", "unsupported", "pending",
                                  text[block.start:block.end], None, block.sources, block.start, block.end,
                                  details=(("reason", "Protected OCR markup needs review."),)))
    retained_ids = {review.id for review in reviews}
    checked = recheck_book(replace(book, reviews=tuple(reviews)), checker)
    refreshed = []
    for review in checked.reviews:
        if (review.id not in retained_ids and review.kind == "spelling"
                and review.start is not None and review.end is not None):
            previous = pending_spelling.get((review.start, review.end, review.original), [])
            if len(previous) == 1:
                review = replace(previous[0], replacement=previous[0].replacement or review.replacement)
        refreshed.append(review)
    return replace(checked, reviews=tuple(refreshed))


def recheck_book(book: BookText, checker: Checker) -> BookText:
    approved = {dictionary_key(word) for word in book.dictionary}
    book_text = book.text
    intervals: list[tuple[int, int]] = []
    for start, end in sorted((review.start, review.end) for review in book.reviews
                             if review.kind == "spelling" and review.status != "stale"
                             and review.start is not None and review.end is not None
                             and review.start < review.end):
        if intervals and start <= intervals[-1][1]:
            intervals[-1] = (intervals[-1][0], max(end, intervals[-1][1]))
        else:
            intervals.append((start, end))
    run_ends: list[int] = []
    for run in book.runs:
        run_ends.append((run_ends[-1] if run_ends else 0) + len(run.text))
    additions: list[Review] = []
    for block in book.blocks:
        if block.protected or block.kind == "scene_break":
            continue
        text = book_text[block.start:block.end]
        for start, end, original, replacement in checker.check(text):
            if (not isinstance(start, int) or not isinstance(end, int) or not 0 <= start < end <= len(text)
                    or text[start:end] != original or (replacement is not None and not isinstance(replacement, str))):
                raise ValueError("The spelling checker returned an invalid range or replacement.")
            if dictionary_key(original) in approved:
                continue
            start += block.start
            end += block.start
            insertion = bisect_left(intervals, (start,))
            if ((insertion and intervals[insertion - 1][1] > start)
                    or (insertion < len(intervals) and intervals[insertion][0] < end)):
                continue
            intervals.insert(insertion, (start, end))
            sources: list[SourceSpan] = []
            index = bisect_right(run_ends, start)
            while index < len(book.runs):
                run = book.runs[index]
                offset = run_ends[index - 1] if index else 0
                if offset >= end:
                    break
                if run.exact_source:
                    source = run.sources[0]
                    span = SourceSpan(source.page, source.start + max(start - offset, 0),
                                      source.start + min(end - offset, len(run.text)))
                    sources.append(span)
                else:
                    sources.extend(run.sources)
                index += 1
            additions.append(Review(f"recheck-{uuid.uuid4()}", "spelling", "pending", original,
                                    replacement, tuple(dict.fromkeys(sources)), start, end))
    mapped_findings = Counter(
        (review.original, review.replacement, review.sources)
        for review in book.reviews + tuple(additions)
        if review.kind == "spelling" and review.status != "stale"
        and review.start is not None and review.end is not None and review.sources
        and book_text[review.start:review.end] == (
            review.replacement if review.status == "accepted" else review.original
        )
    )
    retained = tuple(
        review for review in book.reviews
        if not (review.kind == "spelling" and review.status in ("pending", "stale")
                and review.previous_status not in ("accepted", "rejected")
                and review.start is None and review.original
                and (review.original not in book_text
                     or mapped_findings[(review.original, review.replacement, review.sources)] == 1))
    )
    return suggest_word_joins(replace(book, reviews=retained + tuple(additions)))
