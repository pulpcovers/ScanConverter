"""Recheck spelling and missing word joins without overwriting review decisions."""

import uuid
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import replace
from typing import Protocol

from book_document import BookText, Review, SourceSpan, suggest_word_joins
from dictionary_utils import dictionary_key


class Checker(Protocol):
    def check(self, text: str) -> list[tuple[int, int, str, str | None]]: ...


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
                and review.start is None and review.original
                and (review.original not in book_text
                     or mapped_findings[(review.original, review.replacement, review.sources)] == 1))
    )
    return suggest_word_joins(replace(book, reviews=retained + tuple(additions)))
