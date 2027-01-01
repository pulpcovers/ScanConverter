"""Source-aware text operations for the planned whole-book editor."""

import hashlib
import json
import re
import sqlite3
import threading
import unicodedata
import uuid
from bisect import bisect_right
from dataclasses import dataclass, replace
from functools import cached_property
from itertools import accumulate
from typing import Literal

from dictionary_utils import dictionary_entries

WORD_JOIN_HYPHENS = "-\u00ad\u2010\u2011\u2012\u2013\u2014"
BlockKind = Literal["paragraph", "part", "chapter", "section", "quote", "scene_break",
                    "heading1", "heading2", "heading3", "heading4", "heading5", "heading6"]
VISUAL_HEADINGS: tuple[BlockKind, ...] = ("heading1", "heading2", "heading3", "heading4", "heading5", "heading6")
_HEADING_LEVELS = {"part": 1, "chapter": 2, "section": 3,
                   **{name: index for index, name in enumerate(VISUAL_HEADINGS, 1)}}


def heading_level(kind: str) -> int | None:
    return _HEADING_LEVELS.get(kind)


@dataclass(frozen=True)
class SourceSpan:
    page: int
    start: int
    end: int

    def __post_init__(self) -> None:
        if self.page < 1 or self.start < 0 or self.end <= self.start:
            raise ValueError("Invalid source span.")


@dataclass(frozen=True)
class TextRun:
    text: str
    bold: bool = False
    italic: bool = False
    origin: Literal["ocr", "inserted", "corrected"] = "inserted"
    sources: tuple[SourceSpan, ...] = ()
    exact_source: bool = False

    def __post_init__(self) -> None:
        if not self.text:
            raise ValueError("Text runs cannot be empty.")
        if self.origin not in ("ocr", "inserted", "corrected"):
            raise ValueError("Invalid text origin.")
        if self.origin == "inserted" and self.sources:
            raise ValueError("Inserted text cannot have source spans.")
        if self.exact_source and (
            self.origin != "ocr" or len(self.sources) != 1
            or self.sources[0].end - self.sources[0].start != len(self.text)
        ):
            raise ValueError("An exact source must match the OCR run's length.")


@dataclass(frozen=True)
class PageMarker:
    page: int
    position: int
    ambiguous: bool = False

    def __post_init__(self) -> None:
        if self.page < 1 or self.position < 0:
            raise ValueError("Invalid page marker.")


@dataclass(frozen=True)
class Block:
    id: str
    kind: BlockKind
    start: int
    end: int
    centered: bool = False
    protected: bool = False
    sources: tuple[SourceSpan, ...] = ()

    def __post_init__(self) -> None:
        if (not self.id or self.kind not in
                ("paragraph", "part", "chapter", "section", "quote", "scene_break", *VISUAL_HEADINGS)
                or self.start < 0 or self.end < self.start
                or (self.kind == "scene_break" and self.start != self.end)):
            raise ValueError("Invalid book block.")


@dataclass(frozen=True)
class Review:
    id: str
    kind: Literal["spelling", "removal", "join", "chapter", "boundary", "unsupported"]
    status: Literal["pending", "accepted", "rejected", "stale"]
    original: str
    replacement: str | None
    sources: tuple[SourceSpan, ...]
    start: int | None
    end: int | None
    previous_status: str | None = None
    details: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if (not self.id or self.kind not in
                ("spelling", "removal", "join", "chapter", "boundary", "unsupported")
                or self.status not in ("pending", "accepted", "rejected", "stale")):
            raise ValueError("Invalid review item.")
        if (self.start is None) != (self.end is None):
            raise ValueError("Review positions must both be present or absent.")
        if self.start is not None and (self.start < 0 or self.end is None or self.end < self.start):
            raise ValueError("Invalid review range.")


@dataclass(frozen=True)
class BookText:
    runs: tuple[TextRun, ...]
    markers: tuple[PageMarker, ...]
    blocks: tuple[Block, ...] = ()
    reviews: tuple[Review, ...] = ()
    dictionary: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        length = sum(len(run.text) for run in self.runs)
        positions = [marker.position for marker in self.markers]
        pages = [marker.page for marker in self.markers]
        if any(position > length for position in positions) or positions != sorted(positions):
            raise ValueError("Page markers must be ordered within the text.")
        if len(set(pages)) != len(pages) or pages != sorted(pages):
            raise ValueError("Page markers must have unique, ordered page numbers.")
        if len({block.id for block in self.blocks}) != len(self.blocks):
            raise ValueError("Book block IDs must be unique.")
        if len({review.id for review in self.reviews}) != len(self.reviews):
            raise ValueError("Review IDs must be unique.")
        if tuple(dictionary_entries(self.dictionary).values()) != self.dictionary:
            raise ValueError("Dictionary entries must be normalized and unique.")
        previous_end = 0
        have_chapter = False
        text = self.text if self.blocks else ""
        for block in self.blocks:
            if block.start < previous_end or block.end > length:
                raise ValueError("Book blocks must be ordered within the text.")
            if text[previous_end:block.start].strip("\n"):
                raise ValueError("Text outside blocks must be a paragraph separator.")
            if block.kind == "part":
                have_chapter = False
            elif block.kind == "chapter":
                have_chapter = True
            elif block.kind == "section" and not have_chapter:
                raise ValueError("A section requires a preceding chapter.")
            previous_end = block.end
        if self.blocks and text[previous_end:].strip("\n"):
            raise ValueError("Text outside blocks must be a paragraph separator.")
        for review in self.reviews:
            if review.end is not None and review.end > length:
                raise ValueError("Review range is outside the book.")

    @cached_property
    def text(self) -> str:
        return "".join(run.text for run in self.runs)

    @cached_property
    def _run_starts(self) -> list[int]:
        return list(accumulate((len(run.text) for run in self.runs), initial=0))


def _run_at(book: BookText, position: int) -> TextRun:
    """Return the run holding the character at position, as _range_parts(position, position + 1) would."""
    if position < 0:
        raise ValueError("Invalid selection.")
    if position >= len(book.text):
        raise ValueError("Text position is outside the book.")
    return book.runs[bisect_right(book._run_starts, position) - 1]


def _split_run(run: TextRun, offset: int) -> tuple[TextRun, TextRun]:
    if not 0 < offset < len(run.text):
        raise ValueError("A run must be split inside its text.")
    if run.exact_source:
        source = run.sources[0]
        left_sources = (SourceSpan(source.page, source.start, source.start + offset),)
        right_sources = (SourceSpan(source.page, source.start + offset, source.end),)
    else:
        left_sources = right_sources = run.sources
    return (
        replace(run, text=run.text[:offset], sources=left_sources),
        replace(run, text=run.text[offset:], sources=right_sources),
    )


def _merge_runs(left: TextRun, right: TextRun) -> TextRun | None:
    """Join two adjacent runs only when no style or provenance would be lost.

    This is the inverse of _split_run: exact OCR runs join only when their
    source ranges are contiguous on one page, and other runs only when their
    origin and (approximate) sources are identical, so typed text is never
    attributed to the scan.
    """
    if (left.bold, left.italic, left.origin, left.exact_source) != (
            right.bold, right.italic, right.origin, right.exact_source):
        return None
    if left.exact_source:
        first, second = left.sources[0], right.sources[0]
        if first.page != second.page or first.end != second.start:
            return None
        return replace(left, text=left.text + right.text,
                       sources=(SourceSpan(first.page, first.start, second.end),))
    if left.sources != right.sources:
        return None
    return replace(left, text=left.text + right.text)


def _join_runs(before: tuple[TextRun, ...], middle: tuple[TextRun, ...],
               after: tuple[TextRun, ...]) -> tuple[TextRun, ...]:
    """Concatenate runs, merging compatible neighbours around the edited middle."""
    joined: list[TextRun] = list(before[-1:])
    for run in middle + after[:1]:
        merged = _merge_runs(joined[-1], run) if joined else None
        if merged is None:
            joined.append(run)
        else:
            joined[-1] = merged
    return before[:-1] + tuple(joined) + after[1:]


def _partition(runs: tuple[TextRun, ...], position: int) -> tuple[tuple[TextRun, ...], tuple[TextRun, ...]]:
    offset = 0
    for index, run in enumerate(runs):
        end = offset + len(run.text)
        if position == offset:
            return runs[:index], runs[index:]
        if offset < position < end:
            left, right = _split_run(run, position - offset)
            return runs[:index] + (left,), (right,) + runs[index + 1:]
        offset = end
    if position == offset:
        return runs, ()
    raise ValueError("Text position is outside the book.")


def _range_parts(book: BookText, start: int, end: int) -> tuple[
    tuple[TextRun, ...], tuple[TextRun, ...], tuple[TextRun, ...]
]:
    if start < 0 or end < start:
        raise ValueError("Invalid selection.")
    before, remaining = _partition(book.runs, start)
    selected, after = _partition(remaining, end - start)
    return before, selected, after


def _joined_paragraph_breaks(book: BookText, start: int, end: int, text: str) -> list[int]:
    """Return edited positions where the edit joins line breaks into a blank line inside a block."""
    editable = [block for block in book.blocks if not block.protected and block.kind != "scene_break"]
    lo = start - 1 if any(block.start < start <= block.end for block in editable) else start
    tail = 1 if any(block.start <= end < block.end for block in editable) else 0
    original = book.text
    window = original[lo:start] + text + original[end:end + tail]
    inserted_end = start + len(text)
    positions = []
    offset = window.find("\n\n")
    while offset >= 0:
        position = lo + offset
        if position < start or position + 2 > inserted_end:
            positions.append(position)
        offset = window.find("\n\n", offset + 1)
    return positions


def _edit_blocks(book: BookText, start: int, end: int, text: str) -> tuple[Block, ...]:
    delta = len(text) - (end - start)
    boundaries: list[tuple[int, int]] = []
    split_separator = False
    for left, right in zip(book.blocks, book.blocks[1:]):
        boundary_start, boundary_end = left.end, right.start
        if start == end and boundary_start < start < boundary_end:
            if (boundary_end - boundary_start != 2 or not text.startswith("\n")
                    or not text.endswith("\n")):
                raise ValueError("Place the cursor in a paragraph before editing.")
            boundaries.extend(((boundary_start, start + 1),
                               (start + len(text) - 1, boundary_end + delta)))
            split_separator = True
            continue
        if start < boundary_end and boundary_start < end and (
                left.protected or right.protected or left.kind == "scene_break" or right.kind == "scene_break"):
            raise ValueError("This edit crosses a protected block or scene break.")
        if boundary_end <= start:
            boundaries.append((boundary_start, boundary_end))
        elif boundary_start >= end:
            boundaries.append((boundary_start + delta, boundary_end + delta))
    for block in book.blocks:
        if ((block.protected and (start < block.end and block.start < end
                                 or start == end and block.start <= start <= block.end))
                or (block.kind == "scene_break" and start <= block.start <= end)):
            raise ValueError("This edit touches protected OCR markup or a scene break.")
    offset = 1 if split_separator else 0
    search_end = len(text) - 1 if split_separator else len(text)
    while True:
        offset = text.find("\n\n", offset, search_end)
        if offset < 0:
            break
        boundaries.append((start + offset, start + offset + 2))
        offset += 2
    # Line breaks joined across the edit edges form a real paragraph break, like typing Enter.
    for position in _joined_paragraph_breaks(book, start, end, text):
        if all(position + 2 <= left or right <= position for left, right in boundaries):
            boundaries.append((position, position + 2))
    boundaries.sort()
    length = len(book.text) + delta
    ranges = []
    previous = 0
    for left, right in boundaries:
        if left < previous or right < left or right > length:
            raise ValueError("The edit would create ambiguous paragraph boundaries.")
        ranges.append((previous, left))
        previous = right
    ranges.append((previous, length))

    candidates: list[list[Block]] = [[] for _ in ranges]
    range_ends = [item[1] for item in ranges]
    for block in book.blocks:
        for left, right, shift in ((block.start, min(block.end, start), 0),
                                   (max(block.start, end), block.end, delta)):
            if left >= right:
                continue
            left += shift
            right += shift
            index = bisect_right(range_ends, left)
            while index < len(ranges) and ranges[index][0] < right:
                if max(left, ranges[index][0]) < min(right, ranges[index][1]):
                    candidates[index].append(block)
                index += 1
        if block.start == block.end and not start <= block.start <= end:
            position = block.start if block.start < start else block.start + delta
            for index, (left, right) in enumerate(ranges):
                if left == right == position:
                    candidates[index].append(block)
                    break

    reserved = {block.id for group in candidates for block in group}
    used: set[str] = set()
    fallback = next((block for block in book.blocks if block.start <= start <= block.end
                     and block.kind != "scene_break" and not block.protected), None)
    result = []
    for index, (left, right) in enumerate(ranges):
        source = next((block for block in candidates[index] if block.id not in used), None)
        if source is None and fallback is not None and fallback.id not in reserved and fallback.id not in used:
            source = fallback
        if source is None and candidates[index]:
            parent = candidates[index][0]
            kind = parent.kind if parent.kind in ("paragraph", "quote") else "paragraph"
            source = Block(uuid.uuid4().hex, kind, left, right, centered=parent.centered,
                           sources=parent.sources)
        if source is None:
            source = Block(uuid.uuid4().hex, "paragraph", left, right)
        used.add(source.id)
        result.append(replace(source, start=left, end=right))
    return tuple(result)


def _spelling_boundary_attached(text: str, position: int, direction: int) -> bool:
    def word_character(char: str) -> bool:
        return char.isalnum() or char == "_" or unicodedata.category(char).startswith("M")

    adjacent = position if direction > 0 else position - 1
    if not 0 <= adjacent < len(text):
        return False
    char = text[adjacent]
    if word_character(char):
        return True
    following = adjacent + direction
    return (char in "'\u2019" and 0 <= following < len(text)
            and word_character(text[following]))


def replace_text(book: BookText, start: int, end: int, text: str,
                 *, bold: bool = False, italic: bool = False) -> BookText:
    before, selected, after = _range_parts(book, start, end)
    original_text = book.text
    if original_text[start:end] == text:
        return book
    affected_block = None
    structural_blocks = None
    if book.blocks:
        matches = [block for block in book.blocks if block.start <= start <= end <= block.end]
        if (len(matches) == 1 and "\n\n" not in text and matches[0].kind != "scene_break"
                and not _joined_paragraph_breaks(book, start, end, text)):
            affected_block = matches[0]
            if affected_block.protected:
                raise ValueError("This block contains unsupported OCR markup and is protected.")
        else:
            structural_blocks = _edit_blocks(book, start, end, text)
    sources = tuple(dict.fromkeys(source for run in selected for source in run.sources))
    added = ()
    if text:
        added = (TextRun(text, bold, italic, "corrected" if sources else "inserted", sources),)
    delta = len(text) - (end - start)
    markers = []
    for marker in book.markers:
        position = marker.position
        if start == end and position == start:
            markers.append(replace(marker, ambiguous=True))
        elif start < position < end:
            markers.append(replace(marker, position=start, ambiguous=True))
        elif position >= end:
            markers.append(replace(marker, position=position + delta))
        else:
            markers.append(marker)
    blocks = structural_blocks if structural_blocks is not None else tuple(
        replace(block, end=block.end + delta) if block == affected_block else
        replace(block, start=block.start + delta, end=block.end + delta)
        if block.start >= end and block != affected_block else block
        for block in book.blocks
    )
    reviews = []
    edited_text = None
    for review in book.reviews:
        if review.start is None or review.end is None:
            reviews.append(review)
        elif (review.kind == "removal" and review.status == "accepted" and review.start == review.end
              and not start < review.start < end):
            # At an insertion point, keep the removal before the newly inserted text.
            point = review.start + delta if start < review.start and end <= review.start else review.start
            reviews.append(replace(review, start=point, end=point))
        elif (review.kind == "spelling" and review.start < review.end
              and ((end <= review.start and end >= review.start - 1)
                   or (start >= review.end and start <= review.end + 1))):
            before_review = end <= review.start
            new_start = review.start + delta if before_review else review.start
            new_end = review.end + delta if before_review else review.end
            direction = -1 if before_review else 1
            old_boundary = review.start if before_review else review.end
            new_boundary = new_start if before_review else new_end
            touches = end == review.start if before_review else start == review.end
            if edited_text is None:
                edited_text = original_text[:start] + text + original_text[end:]
            attached = _spelling_boundary_attached(edited_text, new_boundary, direction)
            if attached and (touches or not _spelling_boundary_attached(original_text, old_boundary, direction)):
                reviews.append(replace(review, status="stale", start=None, end=None,
                                       previous_status=review.previous_status or review.status))
            else:
                reviews.append(replace(review, start=new_start, end=new_end))
        elif start <= review.end and review.start <= end:
            reviews.append(replace(review, status="stale", start=None, end=None,
                                   previous_status=review.previous_status or review.status))
        elif review.start >= end:
            reviews.append(replace(review, start=review.start + delta, end=review.end + delta))
        else:
            reviews.append(review)
    return BookText(_join_runs(before, added, after), tuple(markers), blocks, tuple(reviews), book.dictionary)


def set_style(book: BookText, start: int, end: int, *,
              bold: bool | None = None, italic: bool | None = None) -> BookText:
    before, selected, after = _range_parts(book, start, end)
    if not selected or (bold is None and italic is None):
        return book
    if any(block.protected and start < block.end and block.start < end for block in book.blocks):
        raise ValueError("This selection includes protected OCR markup.")
    if all((bold is None or run.bold == bold) and (italic is None or run.italic == italic)
           for run in selected):
        return book
    styled = tuple(replace(run, bold=run.bold if bold is None else bold,
                           italic=run.italic if italic is None else italic) for run in selected)
    reviews = tuple(
        replace(review, status="stale", start=None, end=None,
                previous_status=review.previous_status or review.status)
        if review.start is not None and review.end is not None
        and start < review.end and review.start < end
        and not (review.kind == "removal" and review.status == "accepted" and review.start == review.end)
        else review
        for review in book.reviews
    )
    return BookText(_join_runs(before, styled, after), book.markers, book.blocks, reviews, book.dictionary)


def set_block_kind(book: BookText, block_id: str,
                   kind: BlockKind) -> BookText:
    selected = next((block for block in book.blocks if block.id == block_id), None)
    if selected is None:
        raise ValueError("The selected block no longer exists.")
    if selected.protected:
        raise ValueError("This block contains unsupported OCR markup and is protected.")
    if kind == "scene_break":
        raise ValueError("Scene breaks require a structural insertion.")
    blocks = tuple(replace(block, kind=kind) if block.id == block_id else block for block in book.blocks)
    reviews = tuple(
        replace(review, status="stale", start=None, end=None,
                previous_status=review.previous_status or review.status)
        if selected.kind != kind and review.kind == "chapter"
        and review.start == selected.start and review.end == selected.end else review
        for review in book.reviews
    )
    return BookText(book.runs, book.markers, blocks, reviews, book.dictionary)


def set_block_alignment(book: BookText, block_id: str, *, centered: bool) -> BookText:
    selected = next((block for block in book.blocks if block.id == block_id), None)
    if selected is None or selected.kind == "scene_break":
        raise ValueError("The selected text block no longer exists.")
    if selected.protected:
        raise ValueError("This block contains unsupported OCR markup and is protected.")
    blocks = tuple(replace(block, centered=centered) if block.id == block_id else block
                   for block in book.blocks)
    return BookText(book.runs, book.markers, blocks, book.reviews, book.dictionary)


def set_dictionary(book: BookText, words: list[str]) -> BookText:
    entries = dictionary_entries(words)
    return replace(book, dictionary=tuple(entries[key] for key in sorted(entries)))


def insert_scene_break(book: BookText, position: int) -> BookText:
    updated = replace_text(book, position, position, "\n\n\n\n")
    scene_position = position + 2
    matches = [block for block in updated.blocks if block.start == block.end == scene_position]
    if len(matches) != 1 or matches[0].kind != "paragraph":
        raise ValueError("The scene break cannot be placed at this location.")
    blocks = tuple(replace(block, kind="scene_break") if block.id == matches[0].id else block
                   for block in updated.blocks)
    return replace(updated, blocks=blocks)


def remove_scene_break(book: BookText, block_id: str) -> BookText:
    index = next((index for index, block in enumerate(book.blocks) if block.id == block_id), None)
    if index is None or book.blocks[index].kind != "scene_break":
        raise ValueError("The scene break no longer exists.")
    scene = book.blocks[index]
    if scene.protected:
        raise ValueError("This scene break is protected.")
    if len(book.blocks) == 1:
        return replace(book, blocks=())
    temporary = replace(book, blocks=tuple(
        replace(block, kind="paragraph") if block.id == block_id else block for block in book.blocks
    ))
    if index + 1 < len(book.blocks):
        return replace_text(temporary, scene.end, book.blocks[index + 1].start, "")
    return replace_text(temporary, book.blocks[index - 1].end, scene.start, "")


def resolve_as_literal(book: BookText, review_id: str) -> BookText:
    review = next((item for item in book.reviews if item.id == review_id), None)
    if (review is None or review.kind != "unsupported" or review.status != "pending"
            or review.start is None or review.end is None
            or book.text[review.start:review.end] != review.original):
        raise ValueError("The unsupported markup issue no longer matches the book.")
    blocks = [block for block in book.blocks if block.start == review.start
              and block.end == review.end and block.protected]
    if len(blocks) != 1:
        raise ValueError("The protected block cannot be resolved safely.")
    return replace(book,
                   blocks=tuple(replace(block, protected=False) if block.id == blocks[0].id else block
                                for block in book.blocks),
                   reviews=tuple(replace(item, status="accepted") if item.id == review_id else item
                                 for item in book.reviews))


def set_review_replacement(book: BookText, review_id: str, replacement: str) -> BookText:
    review = next((item for item in book.reviews if item.id == review_id), None)
    if review is None or review.kind != "spelling" or review.status not in ("pending", "rejected"):
        raise ValueError("Select an unresolved spelling suggestion before changing its replacement.")
    if not replacement or "\n" in replacement:
        raise ValueError("Enter a nonempty replacement without line breaks.")
    if review.start is None or review.end is None or book.text[review.start:review.end] != review.original:
        raise ValueError("The spelling suggestion no longer matches the book.")
    return replace(book, reviews=tuple(
        replace(item, replacement=replacement, status="pending") if item.id == review_id else item
        for item in book.reviews
    ))


def set_removal_decision(book: BookText, review_id: str,
                         decision: Literal["accepted", "rejected"]) -> BookText:
    if decision not in ("accepted", "rejected"):
        raise ValueError("Invalid review decision.")
    review = next((item for item in book.reviews if item.id == review_id), None)
    if (review is None or review.kind != "removal" or review.status not in ("accepted", "rejected")
            or review.start is None or review.end is None):
        raise ValueError("The removal is unavailable or cannot be mapped safely.")
    if review.status == decision:
        return book
    expected = "" if review.status == "accepted" else review.original
    if book.text[review.start:review.end] != expected:
        raise ValueError("The removal no longer matches the book.")
    if decision == "rejected":
        if (len(review.sources) != 1
                or review.sources[0].end - review.sources[0].start != len(review.original)
                or re.search(r"[*_`\\\[\]<>#&\r]", review.original)
                or re.search(r"(?m)^ {0,3}[-+](?:[ \t]|$)", review.original)):
            raise ValueError("This removal contains markup or uncertain provenance and cannot be restored safely.")
        changed = replace_text(book, review.start, review.end, review.original)
        end = review.start + len(review.original)
        before, restored, after = _range_parts(changed, review.start, end)
        if not restored:
            raise ValueError("The removal cannot be restored.")
        restored = (TextRun(review.original, origin="ocr", sources=review.sources, exact_source=True),)
        changed = replace(changed, runs=_join_runs(before, restored, after))
    else:
        changed = replace_text(book, review.start, review.end, "")
        end = review.start
    return replace(changed, reviews=tuple(
        replace(item, status=decision, start=review.start, end=end, previous_status=None)
        if item.id == review_id else item for item in changed.reviews
    ))


def suggest_word_joins(book: BookText) -> BookText:
    text = book.text
    reviews = list(book.reviews)
    existing = {(dict(item.details).get("left_page"), dict(item.details).get("right_page"))
                for item in book.reviews if item.kind == "join"}
    boundaries: set[tuple[int, int]] = set()
    decided_boundaries: set[tuple[int, int]] = set()
    for item in book.reviews:
        if item.kind == "boundary" and (
                "left_page" in dict(item.details) or re.match(r"^Pages \d+-\d+: ", item.original)):
            pages = boundary_pages(item)
            boundaries.add(pages)
            if item.status == "accepted" and item.replacement in ("continue", "separate", "word"):
                decided_boundaries.add(pages)

    def word_character(char: str) -> bool:
        return char.isalpha() or unicodedata.category(char).startswith("M")

    for index, (left_marker, right_marker) in enumerate(zip(book.markers, book.markers[1:])):
        left_page, right_page = left_marker.page, right_marker.page
        if (right_page != left_page + 1 or (str(left_page), str(right_page)) in existing
                or (left_page, right_page) in decided_boundaries):
            continue
        tail = text[left_marker.position:right_marker.position].rstrip()
        plain_tail = tail.rstrip("*_")
        if not plain_tail or plain_tail[-1] not in WORD_JOIN_HYPHENS:
            continue
        hyphen_position = left_marker.position + len(plain_tail) - 1
        start = hyphen_position
        while start > left_marker.position and word_character(text[start - 1]):
            start -= 1
        right_limit = book.markers[index + 2].position if index + 2 < len(book.markers) else len(text)
        right_start = right_marker.position
        while right_start < right_limit and text[right_start].isspace():
            right_start += 1
        end = right_start
        while end < right_limit and word_character(text[end]):
            end += 1
        details = (("left_page", str(left_page)), ("right_page", str(right_page)),
                   ("word_join", "1"))
        warning = Review(f"word-break-{left_page}-{right_page}", "boundary", "pending",
                         f"Pages {left_page}-{right_page}: page ends with hyphen; inspect the split word.",
                         None, (), None, None, details=details)
        try:
            if tail != plain_tail:
                raise ValueError("OCR markup interrupts the hyphenated word; review the boundary manually.")
            if start == hyphen_position or right_start == end:
                raise ValueError("Two word fragments could not be located; inspect the adjacent scans.")
            seam_start, seam_end = paragraph_boundary_range(book, warning)
            if (seam_start, seam_end) != (hyphen_position + 1, right_start):
                raise ValueError("The page marker does not uniquely locate the split word.")
            sources: list[SourceSpan] = []
            for first, last, page in ((start, hyphen_position + 1, left_page),
                                       (right_start, end, right_page)):
                _, runs, _ = _range_parts(book, first, last)
                if any({source.page for source in run.sources} != {page} for run in runs):
                    raise ValueError("The word fragments do not have unique source pages.")
                sources.extend(source for run in runs for source in run.sources)
        except ValueError as exc:
            if (left_page, right_page) not in boundaries:
                reviews.append(replace(warning, details=details + (("reason", str(exc)),)))
                boundaries.add((left_page, right_page))
            continue
        first, second = text[start:hyphen_position], text[right_start:end]
        hyphen = text[hyphen_position]
        reviews.append(Review(
            f"join-current-{left_page}-{right_page}", "join", "pending", first + hyphen + second,
            first + second, tuple(dict.fromkeys(sources)), start, end,
            details=details + (("left_fragment", first), ("right_fragment", second),
                               ("hyphen", hyphen), ("paragraph_separator", text[seam_start:seam_end])),
        ))
    return replace(book, reviews=tuple(reviews))


def boundary_pages(review: Review) -> tuple[int, int]:
    if review.kind != "boundary":
        raise ValueError("Select a paragraph-boundary issue.")
    details = dict(review.details)
    if "left_page" in details and "right_page" in details:
        try:
            left, right = int(details["left_page"]), int(details["right_page"])
        except ValueError as exc:
            raise ValueError("The boundary has invalid source pages.") from exc
    else:
        # Early whole-book documents stored assembly warnings without structured pages.
        match = re.match(r"^Pages (\d+)-(\d+): ", review.original)
        if match is None:
            raise ValueError("This warning has no identifiable adjacent-page boundary.")
        left, right = map(int, match.groups())
    if left < 1 or right != left + 1:
        raise ValueError("The boundary must refer to adjacent source pages.")
    return left, right


def boundary_word_join(book: BookText, review: Review) -> Review | None:
    left, right = boundary_pages(review)
    matches = [item for item in book.reviews if item.kind == "join"
               and dict(item.details).get("left_page") == str(left)
               and dict(item.details).get("right_page") == str(right)]
    if len(matches) > 1:
        raise ValueError("The boundary has multiple word-join decisions.")
    return matches[0] if matches else None


def paragraph_boundary_range(book: BookText, review: Review) -> tuple[int, int]:
    left_page, right_page = boundary_pages(review)
    if review.status == "stale":
        raise ValueError("The boundary changed; review its text manually.")
    marker_index = bisect_right(book.markers, right_page, key=lambda item: item.page) - 1
    marker = book.markers[marker_index] if marker_index >= 0 and book.markers[marker_index].page == right_page else None
    left_index = bisect_right(book.markers, left_page, key=lambda item: item.page) - 1
    if marker is None or left_index < 0 or book.markers[left_index].page != left_page:
        raise ValueError("The boundary's source pages are unavailable.")
    text = book.text
    position = marker.position
    start = position
    while start > 0 and text[start - 1].isspace():
        start -= 1
    end = position
    while end < len(text) and text[end].isspace():
        end += 1
    if start == 0 or end >= len(text) or text[start:end] not in ("", " ", "\n\n"):
        raise ValueError("The paragraph separator cannot be mapped safely.")
    left_position = start - 1
    if not _run_at(book, left_position).sources and text[left_position] in WORD_JOIN_HYPHENS:
        join = boundary_word_join(book, review)
        if join is not None and join.status == "rejected" and join.start is not None and join.end is not None:
            details = dict(join.details)
            left, right = details.get("left_fragment"), details.get("right_fragment")
            if not left or not right:
                raise ValueError("The word join lacks its source evidence.")
            expected = left + details.get("hyphen", "-") + details.get("paragraph_separator", "\n\n") + right
            if (text[join.start:join.end] == expected
                    and left_position == join.start + len(left)):
                left_position -= 1
    for first, page in ((left_position, left_page), (end, right_page)):
        if {source.page for source in _run_at(book, first).sources} != {page}:
            raise ValueError("The boundary no longer has unique source text on both sides.")
    blocks = []
    for point in (start - 1, end):
        index = bisect_right(book.blocks, point, key=lambda block: block.start) - 1
        if index >= 0 and point < book.blocks[index].end and not (blocks and blocks[-1] is book.blocks[index]):
            blocks.append(book.blocks[index])
    if not blocks or any(block.kind != "paragraph" or block.protected or block.centered for block in blocks):
        raise ValueError("Only ordinary, unprotected paragraphs can be joined or separated.")
    if start != end and text[start:end] == "\n\n":
        if len(blocks) != 2 or blocks[0].end != start or blocks[1].start != end:
            raise ValueError("The paragraph separator no longer matches the block structure.")
    elif len(blocks) != 1:
        raise ValueError("The boundary crosses incompatible blocks.")
    return start, end


def set_paragraph_decision(book: BookText, review_id: str,
                           decision: Literal["continue", "separate"]) -> BookText:
    if decision not in ("continue", "separate"):
        raise ValueError("Invalid paragraph-boundary decision.")
    review = next((item for item in book.reviews if item.id == review_id), None)
    if review is None:
        raise ValueError("The boundary issue no longer exists.")
    left_page, right_page = boundary_pages(review)
    join = boundary_word_join(book, review)
    if join is not None and join.status != "rejected":
        raise ValueError("Resolve the word join before changing the paragraph boundary.")
    start, end = paragraph_boundary_range(book, review)
    if join is not None:
        join_details = dict(join.details)
        left, right = join_details.get("left_fragment"), join_details.get("right_fragment")
        previous_separator = join_details.get("paragraph_separator", "\n\n")
        if (not left or not right or join.start is None or join.end is None
                or previous_separator not in ("", " ", "\n\n")
                or book.text[join.start:join.end] != left + join_details.get("hyphen", "-") + previous_separator + right
                or start != join.start + len(left) + 1 or end != start + len(previous_separator)):
            raise ValueError("The split word can no longer be mapped safely.")
    separator = " " if decision == "continue" else "\n\n"
    changed = replace_text(book, start, end, separator)
    if join is not None:
        if join.start is None or join.end is None:
            raise ValueError("The split word can no longer be mapped safely.")
        join_details = dict(join.details)
        join_details["paragraph_separator"] = separator
        changed = replace(changed, reviews=tuple(
            replace(item, status="rejected", start=join.start,
                    end=join.end + len(separator) - (end - start),
                    previous_status=None, details=tuple(join_details.items()))
            if item.id == join.id else item for item in changed.reviews
        ))
    markers = tuple(replace(marker, position=start + len(separator))
                    if marker.page == right_page else marker for marker in changed.markers)
    details = dict(review.details)
    details.update(left_page=str(left_page), right_page=str(right_page))
    return replace(changed, markers=markers, reviews=tuple(
        replace(item, status="accepted", replacement=decision, start=start,
                end=start + len(separator), previous_status=None, details=tuple(details.items()))
        if item.id == review_id else item for item in changed.reviews
    ))


def remap_word_join(book: BookText, review: Review) -> Review | None:
    """Relocate an unmapped or stale word join from its page marker and current text."""
    if review.kind != "join":
        return None
    details = dict(review.details)
    left, right = details.get("left_fragment"), details.get("right_fragment")
    try:
        right_page = int(details.get("right_page", ""))
    except ValueError:
        return None
    marker = next((item for item in book.markers if item.page == right_page), None)
    if not left or not right or marker is None:
        return None
    text = book.text
    position = marker.position

    def bounded(start: int, end: int) -> bool:
        return ((start == 0 or not text[start - 1].isalpha())
                and (end == len(text) or not text[end].isalpha()))

    start, end = position - len(left), position + len(right)
    if start >= 0 and text[start:end] == left + right and bounded(start, end):
        return replace(review, status="accepted", start=start, end=end, previous_status=None)
    for separator in ("\n\n", " ", ""):
        start = position - len(separator) - 1 - len(left)
        if start < 0 or text[start:start + len(left)] != left or not bounded(start, end):
            continue
        hyphen = text[start + len(left)]
        if (hyphen in WORD_JOIN_HYPHENS
                and text[start + len(left) + 1:position] == separator and text[position:end] == right):
            details.update(hyphen=hyphen, paragraph_separator=separator)
            status = "rejected" if review.previous_status == "rejected" else "pending"
            return replace(review, status=status, start=start, end=end, previous_status=None,
                           details=tuple(details.items()))
    return None


def resolve_boundary_manually(book: BookText, review_id: str) -> BookText:
    review = next((item for item in book.reviews if item.id == review_id), None)
    if review is None or review.kind != "boundary":
        raise ValueError("Select a page-boundary issue.")
    return replace(book, reviews=tuple(
        replace(item, status="accepted", replacement="manual", previous_status=None)
        if item.id == review_id else item for item in book.reviews
    ))


def set_join_decision(book: BookText, review_id: str,
                      decision: Literal["accepted", "rejected"]) -> BookText:
    if decision not in ("accepted", "rejected"):
        raise ValueError("Invalid review decision.")
    review = next((item for item in book.reviews if item.id == review_id), None)
    if (review is not None and review.kind == "join"
            and (review.status == "stale" or review.start is None or review.end is None)):
        remapped = remap_word_join(book, review)
        if remapped is not None:
            book = replace(book, reviews=tuple(remapped if item.id == review_id else item
                                               for item in book.reviews))
            review = remapped
    if (review is None or review.kind != "join" or review.status == "stale"
            or review.start is None or review.end is None):
        raise ValueError("The word join is unavailable or cannot be mapped safely.")
    details = dict(review.details)
    try:
        left, right = details["left_fragment"], details["right_fragment"]
        right_page = int(details["right_page"])
    except (KeyError, ValueError) as exc:
        raise ValueError("The word join lacks its source evidence.") from exc
    separator = details.get("paragraph_separator", "\n\n")
    hyphen = details.get("hyphen", "-")
    if len(hyphen) != 1 or hyphen not in WORD_JOIN_HYPHENS:
        raise ValueError("The word join has an invalid hyphen.")
    if separator not in ("", " ", "\n\n"):
        raise ValueError("The word join has an invalid paragraph separator.")
    split = hyphen + separator
    expected = left + right if review.status == "accepted" else left + split + right
    if book.text[review.start:review.end] != expected:
        raise ValueError("The word join no longer matches the book.")
    changed = book
    end = review.end
    position = review.start + len(left)
    if decision == "accepted" and review.status != "accepted":
        changed = replace_text(book, position, position + len(split), "")
        end -= len(split)
    elif decision == "rejected" and review.status == "accepted":
        changed = replace_text(book, position, position, split)
        end += len(split)
        markers = tuple(
            replace(marker, position=position + len(split), ambiguous=True)
            if marker.page >= right_page and marker.position == position else marker
            for marker in changed.markers
        )
        changed = replace(changed, markers=markers)
    reviews = tuple(
        replace(item, status=decision, start=review.start, end=end, previous_status=None)
        if item.id == review_id else item for item in changed.reviews
    )
    previously_live = {item.id for item in book.reviews if item.status != "stale"}
    updated = []
    for item in reviews:
        if (item.kind == "boundary" and item.id in previously_live
                and (dict(item.details).get("word_join") == "1"
                     or item.original.endswith(("word join needs review.",
                                                "possible word break not automatically checked.")))
                and boundary_pages(item) == (right_page - 1, right_page)):
            item = replace(item, status="accepted",
                           replacement="word" if decision == "accepted" else
                           ("continue" if separator == " " else "separate"),
                           start=None, end=None, previous_status=None)
        updated.append(item)
    return replace(changed, reviews=tuple(updated))


def set_chapter_decision(book: BookText, review_id: str,
                         decision: Literal["accepted", "rejected"]) -> BookText:
    if decision not in ("accepted", "rejected"):
        raise ValueError("Invalid review decision.")
    review = next((item for item in book.reviews if item.id == review_id), None)
    if (review is None or review.kind != "chapter" or review.status == "stale"
            or review.start is None or review.end is None):
        raise ValueError("The chapter candidate is unavailable or cannot be mapped safely.")
    block_id = dict(review.details).get("book_block_id")
    block = next((item for item in book.blocks if item.id == block_id), None)
    if (block is None or block.start != review.start or block.end != review.end
            or " ".join(book.text[block.start:block.end].split()) != " ".join(review.original.split())):
        raise ValueError("The chapter candidate no longer matches the book.")
    if review.status == decision:
        return book
    if review.status == "accepted" and block.kind != "chapter":
        raise ValueError("The chapter's structure has changed.")
    if review.status != "accepted" and block.kind not in ("paragraph", *VISUAL_HEADINGS):
        raise ValueError("The chapter candidate is no longer an ordinary paragraph.")
    changed = book
    if decision == "accepted":
        changed = set_block_kind(book, block.id, "chapter")
    elif review.status == "accepted":
        original_kind = dict(review.details).get("original_block_kind", "paragraph")
        restored_kind: BlockKind = "paragraph"
        if original_kind != "paragraph":
            for kind in VISUAL_HEADINGS:
                if kind == original_kind:
                    restored_kind = kind
                    break
            else:
                raise ValueError("The chapter candidate has an invalid original block kind.")
        changed = set_block_kind(book, block.id, restored_kind)
    return replace(changed, reviews=tuple(
        replace(item, status=decision, start=block.start, end=block.end, previous_status=None)
        if item.id == review_id else item for item in changed.reviews
    ))


def set_review_decision(book: BookText, review_id: str,
                        decision: Literal["accepted", "rejected"]) -> BookText:
    if decision not in ("accepted", "rejected"):
        raise ValueError("Invalid review decision.")
    review = next((item for item in book.reviews if item.id == review_id), None)
    if review is None or review.kind != "spelling" or review.status == "stale":
        raise ValueError("The spelling suggestion is unavailable or stale.")
    expected = review.replacement if review.status == "accepted" else review.original
    if (review.start is None or review.end is None
            or expected is None or book.text[review.start:review.end] != expected):
        raise ValueError("The spelling suggestion no longer matches the book.")
    if review.status == decision:
        return book
    updated = book
    end = review.end
    if decision == "accepted" or review.status == "accepted":
        if review.status == "accepted" and review.start == review.end and review.original:
            raise ValueError("Undo the deletion to restore its original formatting.")
        if decision == "accepted" and review.replacement is None:
            raise ValueError("The suggestion has no replacement.")
        replacement = review.replacement if decision == "accepted" else review.original
        if replacement is None:
            raise ValueError("The suggestion has no replacement.")
        _, selected, _ = _range_parts(book, review.start, review.end)
        styles = {(run.bold, run.italic) for run in selected}
        if len(styles) > 1:
            raise ValueError("The suggestion spans multiple text styles.")
        bold, italic = next(iter(styles), (False, False))
        updated = replace_text(book, review.start, review.end, replacement,
                               bold=bold, italic=italic)
        end = review.start + len(replacement)
    reviews = tuple(replace(item, status=decision, start=review.start, end=end,
                            previous_status=None) if item.id == review_id else item
                    for item in updated.reviews)
    return BookText(updated.runs, updated.markers, updated.blocks, reviews, updated.dictionary)


_ITEM_ENCODERS = {
    "runs": lambda run: {**vars(run), "sources": [dict(vars(source)) for source in run.sources]},
    "markers": lambda marker: dict(vars(marker)),
    "blocks": lambda block: {**vars(block), "sources": [dict(vars(source)) for source in block.sources]},
    "reviews": lambda review: {**vars(review), "sources": [dict(vars(source)) for source in review.sources],
                               "details": [list(item) for item in review.details]},
}


def _encode(book: BookText) -> dict:
    return {**{key: [encode(item) for item in getattr(book, key)] for key, encode in _ITEM_ENCODERS.items()},
            "dictionary": list(book.dictionary)}


def _decode_run(run: dict) -> TextRun:
    return TextRun(text=run["text"], bold=run["bold"], italic=run["italic"], origin=run["origin"],
                   sources=tuple(SourceSpan(**source) for source in run["sources"]),
                   exact_source=run["exact_source"])


_ITEM_DECODERS = {
    "runs": _decode_run,
    "markers": lambda marker: PageMarker(**marker),
    "blocks": lambda block: Block(**{**block, "sources": tuple(SourceSpan(**s) for s in block.get("sources", []))}),
    "reviews": lambda review: Review(**{**review, "sources": tuple(SourceSpan(**s) for s in review["sources"]),
                                        "details": tuple(tuple(item) for item in review.get("details", []))}),
}


def _decode(value: dict, reference: "tuple[BookText, _Canonical] | None" = None) -> BookText:
    """Decode a document, reusing reference objects whose encoded dict is passed through unchanged."""
    parts = []
    for key, decode in _ITEM_DECODERS.items():
        items = value[key] if key in ("runs", "markers") else value.get(key, [])
        if reference is None:
            parts.append(tuple(decode(item) for item in items))
            continue
        book, canonical = reference
        known = {id(encoded): item for encoded, item in zip(canonical.encoded[key], getattr(book, key))}
        parts.append(tuple(known.get(id(item)) or decode(item) for item in items))
    return BookText(*parts, tuple(value.get("dictionary", [])))


_JSON = json.JSONEncoder(ensure_ascii=False)


@dataclass
class _Canonical:
    """The saved JSON form of a book, split per item so unchanged items can be reused."""
    encoded: dict
    fragments: dict[str, list[str]]
    content: str
    digest: str


_CANONICAL_CACHE: dict[int, tuple[BookText, _Canonical]] = {}
_CANONICAL_CACHE_SIZE = 4
_CANONICAL_LOCK = threading.Lock()


def _canonical(book: BookText, reference: BookText | None = None) -> _Canonical:
    """Return exactly json.dumps(_encode(book), ensure_ascii=False) plus its digest, with caching.

    Items shared by identity with a cached reference book reuse its encoded dicts and JSON fragments.
    The cache holds the books themselves, so identities cannot be recycled while entries exist.
    """
    with _CANONICAL_LOCK:
        cached = _CANONICAL_CACHE.pop(id(book), None)
        if cached is not None:
            _CANONICAL_CACHE[id(book)] = cached
            return cached[1]
        known = _CANONICAL_CACHE.get(id(reference)) if reference is not None else None
    encoded, fragments = {}, {}
    for key, encode in _ITEM_ENCODERS.items():
        lookup = {}
        if known is not None:
            lookup = {id(item): index for index, item in enumerate(getattr(known[0], key))}
        values, texts = [], []
        for item in getattr(book, key):
            index = lookup.get(id(item))
            if index is None:
                value = encode(item)
                values.append(value)
                texts.append(_JSON.encode(value))
            else:
                values.append(known[1].encoded[key][index])
                texts.append(known[1].fragments[key][index])
        encoded[key], fragments[key] = values, texts
    encoded["dictionary"] = list(book.dictionary)
    # Matches json.dumps's default separators, so the content and its digest are unchanged.
    content = ("{" + ", ".join(f'"{key}": [' + ", ".join(fragments[key]) + "]" for key in _ITEM_ENCODERS)
               + ', "dictionary": ' + _JSON.encode(encoded["dictionary"]) + "}")
    result = _Canonical(encoded, fragments, content, _history_digest(content))
    with _CANONICAL_LOCK:
        _CANONICAL_CACHE[id(book)] = (book, result)
        while len(_CANONICAL_CACHE) > _CANONICAL_CACHE_SIZE:
            del _CANONICAL_CACHE[next(iter(_CANONICAL_CACHE))]
    return result


def _sequence_patch(before: list, after: list) -> dict:
    first = 0
    while first < min(len(before), len(after)) and before[first] == after[first]:
        first += 1
    last_before, last_after = len(before), len(after)
    while (last_before > first and last_after > first
           and before[last_before - 1] == after[last_after - 1]):
        last_before -= 1
        last_after -= 1
    return {"index": first, "before": before[first:last_before], "after": after[first:last_after]}


def _patch_sequence(items: list, patch: dict, reverse: bool) -> list:
    index = patch["index"]
    expected = patch["after" if reverse else "before"]
    replacement = patch["before" if reverse else "after"]
    if index < 0 or index > len(items) or items[index:index + len(expected)] != expected:
        raise ValueError("Book history no longer matches the saved document.")
    return items[:index] + replacement + items[index + len(expected):]


def _changed_span(old: str, new: str) -> tuple[int, int, int]:
    limit = min(len(old), len(new))
    prefix = 0
    chunk = 4096
    while prefix + chunk <= limit and old[prefix:prefix + chunk] == new[prefix:prefix + chunk]:
        prefix += chunk
    while prefix < limit and old[prefix] == new[prefix]:
        prefix += 1
    old_end, new_end = len(old), len(new)
    while (old_end - chunk >= prefix and new_end - chunk >= prefix
           and old[old_end - chunk:old_end] == new[new_end - chunk:new_end]):
        old_end -= chunk
        new_end -= chunk
    while old_end > prefix and new_end > prefix and old[old_end - 1] == new[new_end - 1]:
        old_end -= 1
        new_end -= 1
    return prefix, old_end, new_end


def _text_patch(before: str, after: str) -> dict:
    start, old_end, new_end = _changed_span(before, after)
    return {"start": start, "before": before[start:old_end], "after": after[start:new_end]}


def _run_descriptions(runs: list) -> list:
    return [{**{key: value for key, value in run.items() if key != "text"},
             "length": len(run["text"])} for run in runs]


def _run_patch(before: list, after: list) -> dict:
    patch = _sequence_patch(before, after)
    old, new = patch["before"], patch["after"]
    return {"index": patch["index"], "before": _run_descriptions(old),
            "after": _run_descriptions(new),
            "text": _text_patch("".join(run["text"] for run in old),
                                "".join(run["text"] for run in new))}


def _patch_runs(runs: list, patch: dict, reverse: bool) -> list:
    index = patch["index"]
    expected = patch["after" if reverse else "before"]
    replacement = patch["before" if reverse else "after"]
    selected = runs[index:index + len(expected)]
    if index < 0 or index > len(runs) or _run_descriptions(selected) != expected:
        raise ValueError("Book history no longer matches the saved document.")
    text = "".join(run["text"] for run in selected)
    change = patch["text"]
    start = change["start"]
    old = change["after" if reverse else "before"]
    new = change["before" if reverse else "after"]
    if start < 0 or start > len(text) or text[start:start + len(old)] != old:
        raise ValueError("Book history no longer matches the saved document.")
    text = text[:start] + new + text[start + len(old):]
    if sum(run["length"] for run in replacement) != len(text):
        raise ValueError("Book history no longer matches the saved document.")
    updated = []
    position = 0
    for run in replacement:
        length = run["length"]
        updated.append({**{key: value for key, value in run.items() if key != "length"},
                        "text": text[position:position + length]})
        position += length
    return runs[:index] + updated + runs[index + len(expected):]


def _shift_positions(items: list, fields: tuple[str, ...], start: int, delta: int,
                     excluded: set[tuple[int, str]] | None = None) -> list:
    result = []
    for index, item in enumerate(items):
        shifted = {field: item[field] + delta for field in fields
                   if item[field] is not None and item[field] >= start
                   and (excluded is None or (index, field) not in excluded)}
        # Unchanged items keep their identity so decoding and encoding can reuse them.
        result.append({**item, **shifted} if shifted else item)
    return result


_POSITION_FIELDS = {"markers": ("position",), "blocks": ("start", "end"),
                    "reviews": ("start", "end")}


def _history_digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _history_change(before: dict, after: dict, before_digest: str, after_digest: str) -> dict:
    text = _text_patch("".join(run["text"] for run in before["runs"]),
                       "".join(run["text"] for run in after["runs"]))
    shift = {"start": text["start"] + len(text["before"]),
             "delta": len(text["after"]) - len(text["before"])}
    unshifted = {}
    if shift["delta"] < 0:
        for key, fields in _POSITION_FIELDS.items():
            exceptions = [[index, field] for index, item in enumerate(before[key]) for field in fields
                          if item[field] is not None
                          and shift["start"] + shift["delta"] <= item[field] < shift["start"]]
            if exceptions:
                unshifted[key] = exceptions
    patches = {}
    if before["runs"] != after["runs"]:
        patches["runs"] = _run_patch(before["runs"], after["runs"])
    for key in ("markers", "blocks", "reviews", "dictionary"):
        original = before[key]
        if key in _POSITION_FIELDS and shift["delta"]:
            original = _shift_positions(original, _POSITION_FIELDS[key], **shift)
        if original != after[key]:
            patches[key] = _sequence_patch(original, after[key])
    return {"shift": shift, "unshifted": unshifted, "patches": patches,
            "before": before_digest, "after": after_digest}


def _apply_history(encoded: dict, change: dict, reverse: bool) -> dict:
    result = dict(encoded)
    shift = change["shift"]
    patches = change["patches"]
    if not reverse and shift["delta"]:
        for key, fields in _POSITION_FIELDS.items():
            result[key] = _shift_positions(result[key], fields, **shift)
    for key, patch in patches.items():
        if key == "runs":
            result[key] = _patch_runs(result[key], patch, reverse)
        else:
            result[key] = _patch_sequence(result[key], patch, reverse)
    if reverse and shift["delta"]:
        # Exceptions were restored to their shifted positions before reversing the shift.
        threshold = shift["start"] + shift["delta"]
        for key, fields in _POSITION_FIELDS.items():
            excluded = {tuple(item) for item in change["unshifted"].get(key, [])}
            result[key] = _shift_positions(result[key], fields, threshold, -shift["delta"], excluded)
    return result


def ensure_history_format(db: sqlite3.Connection) -> None:
    """Discard legacy history once, within the caller's write transaction."""
    if not db.in_transaction:
        raise ValueError("A write transaction is required.")
    if db.execute("SELECT id FROM book_document WHERE id = 1").fetchone() is None:
        raise ValueError("The book document is missing.")
    columns = {row[1] for row in db.execute("PRAGMA table_info(book_document)")}
    if "history_format" not in columns:
        db.execute("ALTER TABLE book_document ADD COLUMN history_format INTEGER NOT NULL DEFAULT 2")
        db.execute("DELETE FROM book_document_history")
        db.execute("UPDATE book_document SET history_cursor = 0")
    elif db.execute("SELECT history_format FROM book_document WHERE id = 1").fetchone()[0] != 2:
        raise ValueError("Unsupported book history format.")


def create_document(db: sqlite3.Connection, book: BookText) -> None:
    """Create a document in a transaction owned by the caller."""
    if not db.in_transaction:
        raise ValueError("A write transaction is required.")
    db.execute("""
        CREATE TABLE book_document (
            id INTEGER PRIMARY KEY CHECK(id = 1),
            version INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            history_cursor INTEGER NOT NULL,
            content TEXT NOT NULL,
            history_format INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE book_document_history (
            sequence INTEGER PRIMARY KEY,
            change TEXT NOT NULL
        )
    """)
    version = 4 if any(block.kind in VISUAL_HEADINGS for block in book.blocks) else 3
    db.execute("INSERT INTO book_document VALUES (1, ?, 0, 0, ?, 2)",
               (version, json.dumps(_encode(book), ensure_ascii=False)))


def load_document(db: sqlite3.Connection) -> tuple[BookText, int]:
    row = db.execute("SELECT version, revision, content FROM book_document WHERE id = 1").fetchone()
    if row is None:
        raise ValueError("The book document is missing.")
    if row[0] not in (1, 2, 3, 4):
        raise ValueError("Unsupported book document version.")
    return _decode(json.loads(row[2])), row[1]


def save_document(db: sqlite3.Connection, expected_revision: int, book: BookText, *,
                  expected_book: BookText | None = None) -> int:
    """Save a change and reversible patches in the caller's write transaction."""
    if not db.in_transaction:
        raise ValueError("A write transaction is required.")
    if expected_book is None:
        previous, revision = load_document(db)
        if revision != expected_revision:
            raise ValueError("The book changed while editing.")
        before = _canonical(previous)
    else:
        row = db.execute("SELECT version, revision, content FROM book_document WHERE id = 1").fetchone()
        if row is None:
            raise ValueError("The book document is missing.")
        if row[0] not in (1, 2, 3, 4):
            raise ValueError("Unsupported book document version.")
        revision = row[1]
        if revision != expected_revision:
            raise ValueError("The book changed while editing.")
        previous = expected_book
        before = _canonical(expected_book)
        if row[2] != before.content:
            previous, _ = load_document(db)
            if previous != expected_book:
                raise ValueError("The book changed while editing.")
            before = _canonical(previous)
    after = _canonical(book, previous)
    if before.encoded == after.encoded:
        return revision
    ensure_history_format(db)
    row = db.execute("SELECT version, history_cursor FROM book_document WHERE id = 1").fetchone()
    if row is None:
        raise ValueError("The book document is missing.")
    version, cursor = row
    version = max(version, 4 if any(block.kind in VISUAL_HEADINGS for block in book.blocks) else 3)
    change = _history_change(before.encoded, after.encoded, before.digest, after.digest)
    db.execute("DELETE FROM book_document_history WHERE sequence > ?", (cursor,))
    db.execute("INSERT INTO book_document_history (sequence, change) VALUES (?, ?)",
               (cursor + 1, json.dumps(change, ensure_ascii=False)))
    updated = db.execute(
        "UPDATE book_document SET version = ?, revision = ?, history_cursor = ?, content = ? "
        "WHERE id = 1 AND revision = ?",
        (version, revision + 1, cursor + 1, after.content, revision),
    )
    if updated.rowcount != 1:
        raise ValueError("The book changed while editing.")
    return revision + 1


def move_history(db: sqlite3.Connection, expected_revision: int, *, undo: bool,
                 current: BookText | None = None) -> tuple[BookText, int]:
    """Undo or redo one command in the caller's write transaction.

    ``current`` is the caller's copy of the saved book; it is used only if it serializes to exactly
    the stored content, otherwise the stored document is decoded as usual.
    """
    if not db.in_transaction:
        raise ValueError("A write transaction is required.")
    row = db.execute("SELECT version, revision, content FROM book_document WHERE id = 1").fetchone()
    if row is None:
        raise ValueError("The book document is missing.")
    if row[0] not in (1, 2, 3, 4):
        raise ValueError("Unsupported book document version.")
    revision = row[1]
    if revision != expected_revision:
        raise ValueError("The book changed while editing.")
    encoded = _canonical(current) if current is not None else None
    if encoded is None or encoded.content != row[2]:
        current = _decode(json.loads(row[2]))
        encoded = _canonical(current)
    ensure_history_format(db)
    row = db.execute("SELECT version, history_cursor FROM book_document WHERE id = 1").fetchone()
    if row is None:
        raise ValueError("The book document is missing.")
    version, cursor = row
    sequence = cursor if undo else cursor + 1
    history = db.execute("SELECT change FROM book_document_history WHERE sequence = ?", (sequence,)).fetchone()
    if history is None:
        raise ValueError("Nothing to undo." if undo else "Nothing to redo.")
    change = json.loads(history[0])
    if encoded.digest != change["after" if undo else "before"]:
        raise ValueError("Book history no longer matches the saved document.")
    after = _apply_history(encoded.encoded, change, undo)
    book = _decode(after, (current, encoded))
    saved = _canonical(book, current)
    if saved.digest != change["before" if undo else "after"]:
        raise ValueError("Book history no longer matches the saved document.")
    updated = db.execute(
        "UPDATE book_document SET version = ?, revision = ?, history_cursor = ?, content = ? "
        "WHERE id = 1 AND revision = ?",
        (max(version, 3), revision + 1, cursor - 1 if undo else cursor + 1,
         saved.content, revision),
    )
    if updated.rowcount != 1:
        raise ValueError("The book changed while editing.")
    return book, revision + 1
