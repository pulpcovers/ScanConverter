"""Build the planned book document from completed, source-tracked OCR."""

import html
import re
import sqlite3
import string
from bisect import bisect_right
from dataclasses import dataclass, replace
from itertools import accumulate
from pathlib import Path
from typing import Literal

from markdown_it import MarkdownIt
from markdown_it.token import Token

import core
from book_document import (
    Block, BlockKind, BookText, PageMarker, Review, SourceSpan, TextRun, VISUAL_HEADINGS, _range_parts,
    create_document, ensure_history_format, load_document,
    replace_text, resolve_as_literal, set_block_kind, suggest_word_joins,
)
from project_worker_lock import project_worker_lock

UNCLASSIFIED_HEADING = "Heading has no accepted chapter classification."


@dataclass(frozen=True)
class _Piece:
    text: str
    origin: Literal["ocr", "corrected", "inserted"]
    sources: tuple[SourceSpan, ...] = ()
    exact: bool = False
    chapter: int | None = None


def _text(pieces: list[_Piece]) -> str:
    return "".join(piece.text for piece in pieces)


def _slice(pieces: list[_Piece], start: int, end: int, ends: list[int] | None = None) -> list[_Piece]:
    result = []
    if start >= end:
        return result
    index = bisect_right(ends, start) if ends is not None else 0
    position = ends[index - 1] if ends is not None and index else 0
    while index < len(pieces):
        piece = pieces[index]
        following = position + len(piece.text)
        left, right = max(start, position), min(end, following)
        if left < right:
            sources = piece.sources
            if piece.exact:
                source = sources[0]
                sources = (SourceSpan(source.page, source.start + left - position,
                                      source.start + right - position),)
            result.append(replace(piece, text=piece.text[left - position:right - position], sources=sources))
        position = following
        if position >= end:
            break
        index += 1
    return result


def _sources(pieces: list[_Piece]) -> tuple[SourceSpan, ...]:
    result: list[SourceSpan] = []
    for piece in pieces:
        for source in piece.sources:
            if result and result[-1] == source:
                continue
            if result and result[-1].page == source.page and result[-1].end == source.start:
                previous = result.pop()
                result.append(SourceSpan(source.page, previous.start, source.end))
            else:
                result.append(source)
    return tuple(result)


def _raw_piece(page: int, raw: str, start: int, end: int) -> list[_Piece]:
    if start == end:
        return []
    return [_Piece(raw[start:end], "ocr", (SourceSpan(page, start, end),), True)]


def _reviewed_page(page: sqlite3.Row, suggestions: list[sqlite3.Row]) -> list[_Piece]:
    number, raw = page["number"], page["raw_text"]
    pieces: list[_Piece] = []
    offset = 0
    for item in suggestions:
        start, end = item["start"], item["end"]
        if (not 0 <= start <= end <= len(raw) or raw[start:end] != item["original"]
                or item["status"] not in {"pending", "accepted", "rejected", "superseded"}):
            raise ValueError(f"Page {number}: invalid suggestion {item['id']}.")
        if item["status"] == "accepted" and item["no_replacement"]:
            raise ValueError(f"Page {number}: accepted suggestion {item['id']} has no replacement.")
        if item["status"] != "accepted":
            continue
        if start < offset:
            raise ValueError(f"Page {number}: accepted suggestions overlap.")
        pieces.extend(_raw_piece(number, raw, offset, start))
        if item["replacement"]:
            sources = (SourceSpan(number, start, end),) if start < end else ()
            pieces.append(_Piece(item["replacement"], "corrected" if sources else "inserted", sources))
        offset = end
    pieces.extend(_raw_piece(number, raw, offset, len(raw)))
    if _text(pieces) != core.reviewed_text(raw, suggestions):
        raise ValueError(f"Page {number}: reviewed text could not be reconstructed.")
    return pieces


def _chapter_patch(pieces: list[_Piece], start: int, end: int,
                   replacement: str, chapter_id: int) -> list[_Piece]:
    total = len(_text(pieces))
    removed = _slice(pieces, start, end)
    original = _text(removed)
    if original and replacement.count(original) == 1:
        index = replacement.index(original)
        middle = ([_Piece(replacement[:index], "inserted", chapter=chapter_id)] if index else [])
        middle += [replace(piece, chapter=chapter_id) for piece in removed]
        if replacement[index + len(original):]:
            middle.append(_Piece(replacement[index + len(original):], "inserted", chapter=chapter_id))
    elif replacement:
        sources = _sources(removed)
        middle = [_Piece(replacement, "corrected" if sources else "inserted", sources, chapter=chapter_id)]
    else:
        middle = []
    return _slice(pieces, 0, start) + middle + _slice(pieces, end, total)


def _assemble(db: sqlite3.Connection, pages: list[sqlite3.Row],
              suggestions: dict[int, list[sqlite3.Row]]) -> tuple[list[_Piece], list[PageMarker], list[str]]:
    reviewed = {page["number"]: _reviewed_page(page, suggestions[page["number"]]) for page in pages}
    texts = {number: _text(pieces) for number, pieces in reviewed.items()}
    chapters = db.execute("SELECT * FROM chapters ORDER BY page_number, raw_offset, id").fetchall()
    positions: dict[int, list[tuple[int, str, str]]] = {}
    uncertain: set[int] = set()
    chapter_patches: dict[int, list[tuple[int, int, str, int]]] = {}
    for chapter in chapters:
        if chapter["status"] == "rejected":
            continue
        position = core.chapter_position(db, chapter)
        number = chapter["page_number"]
        if position is None:
            uncertain.add(number)
            continue
        positions.setdefault(number, []).append((position, chapter["status"], chapter["title"]))
        if chapter["status"] == "accepted":
            start, end, replacement = core.chapter_heading(texts[number], position, chapter["title"])
            chapter_patches.setdefault(number, []).append((start, end, replacement, chapter["id"]))
    marked: dict[int, list[_Piece]] = {}
    for number, pieces in reviewed.items():
        patches = chapter_patches.get(number, [])
        if core.heading_overlaps([(identifier, start, end) for start, end, _, identifier in patches]):
            raise ValueError(f"Page {number}: chapter headings overlap.")
        for start, end, replacement, identifier in sorted(patches, reverse=True):
            pieces = _chapter_patch(pieces, start, end, replacement, identifier)
        marked[number] = pieces

    joins = {row["left_page"]: row for row in db.execute("SELECT * FROM page_joins")}
    boundaries = {row["left_page"]: row for row in db.execute("SELECT * FROM paragraph_boundaries")}
    result = list(marked[pages[0]["number"]])
    result_length = sum(len(piece.text) for piece in result)
    markers = [PageMarker(pages[0]["number"], 0)]
    for left, right in zip(pages, pages[1:]):
        left_number, right_number = left["number"], right["number"]
        chapter_boundary = core.chapter_boundary_at(
            left_number, texts[left_number], texts[right_number], positions, uncertain,
        )
        outcome, _ = core.resolve_paragraph_boundary(
            db, left_number, texts[left_number], texts[right_number], chapter_boundary,
            joins.get(left_number), boundaries.get(left_number),
        )
        right_pieces = marked[right_number]
        if outcome in {"word", "continue"}:
            following = _text(right_pieces)
            left_end = result_length
            for piece in reversed(result):
                trimmed = piece.text.rstrip()
                left_end -= len(piece.text) - len(trimmed)
                if trimmed:
                    break
            if outcome == "word":
                left_end -= 1
            if left_end < 0:
                raise ValueError(f"Pages {left_number}-{right_number}: invalid word join.")
            while result_length > left_end:
                piece = result.pop()
                piece_start = result_length - len(piece.text)
                if piece_start < left_end:
                    result.extend(_slice([piece], 0, left_end - piece_start))
                result_length = piece_start
            result_length = left_end
            for index in range(len(markers) - 1, -1, -1):
                if markers[index].position <= left_end:
                    break
                markers[index] = replace(markers[index], position=left_end, ambiguous=True)
            if outcome == "continue":
                result.append(_Piece(" ", "inserted"))
                result_length += 1
            right_start = len(following) - len(following.lstrip())
            markers.append(PageMarker(right_number, result_length, right_start > 0))
            result.extend(_slice(right_pieces, right_start, len(following)))
            result_length += len(following) - right_start
        else:
            result.append(_Piece("\n\n", "inserted"))
            result_length += 2
            markers.append(PageMarker(right_number, result_length))
            result.extend(right_pieces)
            result_length += sum(len(piece.text) for piece in right_pieces)
    expected, warnings = core.assemble_book(db)
    if _text(result) != expected:
        raise ValueError("Source-tracked assembly differs from the current book preview.")
    return result, markers, warnings


class _Unsupported(ValueError):
    pass


def _inline_operations(content: str, children: list[Token], base: int) -> list[tuple[int, int, str, bool, bool]]:
    operations: list[tuple[int, int, str, bool, bool]] = []
    position = 0
    bold = italic = 0

    def consume(end: int, value: str) -> None:
        nonlocal position
        operations.append((base + position, base + end, value, bold > 0, italic > 0))
        position = end

    for token in children:
        if token.type in {"em_open", "em_close", "strong_open", "strong_close"}:
            if not content.startswith(token.markup, position):
                raise _Unsupported("Emphasis delimiters cannot be mapped safely.")
            consume(position + len(token.markup), "")
            delta = 1 if token.nesting == 1 else -1
            if token.type.startswith("strong"):
                bold += delta
            else:
                italic += delta
        elif token.type == "text":
            index = 0
            while index < len(token.content):
                char = token.content[index]
                if (content.startswith("\\", position) and position + 1 < len(content)
                        and content[position + 1] == char and char in string.punctuation):
                    consume(position + 2, char)
                    index += 1
                else:
                    match = re.match(r"&(?:#[xX][0-9a-fA-F]+|#[0-9]+|[A-Za-z][A-Za-z0-9]+);",
                                     content[position:])
                    decoded = html.unescape(match.group()) if match else ""
                    if match and decoded != match.group() and token.content.startswith(decoded, index):
                        consume(position + len(match.group()), decoded)
                        index += len(decoded)
                    elif content.startswith(char, position):
                        run_end = index + 1
                        while (run_end < len(token.content)
                               and position + run_end - index < len(content)
                               and content[position + run_end - index] not in "\\&"
                               and token.content[run_end] == content[position + run_end - index]):
                            run_end += 1
                        consume(position + run_end - index, token.content[index:run_end])
                        index = run_end
                    else:
                        raise _Unsupported("Inline text cannot be mapped safely.")
        elif token.type in {"softbreak", "hardbreak"}:
            match = re.match(r"(?:[ ]*|\\)\n", content[position:])
            if not match:
                raise _Unsupported("A line break cannot be mapped safely.")
            consume(position + len(match.group()), "\n" if token.type == "hardbreak" else " ")
        else:
            raise _Unsupported(f"Unsupported Markdown element: {token.type}.")
    if position != len(content) or bold or italic:
        raise _Unsupported("Inline markup could not be mapped completely.")
    return operations


def _normalize_newlines(text: str) -> tuple[str, list[int] | None]:
    """Normalize CR line endings as markdown-it does, with a map back to source offsets."""
    if "\r" not in text:
        return text, None
    parts: list[str] = []
    origin: list[int] = []
    position = 0
    for match in re.finditer(r"\r\n?", text):
        parts.append(text[position:match.start()])
        origin.extend(range(position, match.start()))
        parts.append("\n")
        origin.append(match.start())
        position = match.end()
    parts.append(text[position:])
    origin.extend(range(position, len(text) + 1))
    return "".join(parts), origin


class _Renderer:
    def __init__(self, pieces: list[_Piece]):
        self.pieces = pieces
        self.piece_ends = list(accumulate(len(piece.text) for piece in pieces))
        self.markdown = _text(pieces)
        self.positions: list[int | None] = [None] * (len(self.markdown) + 1)
        self.uncertain = [False] * (len(self.markdown) + 1)
        self.cursor = 0
        self.length = 0
        self.runs: list[TextRun] = []
        self.blocks: list[Block] = []
        self.issues: list[Review] = []
        self.chapter_blocks: dict[int, Block] = {}

    def _point(self, index: int, value: int, uncertain: bool = False) -> None:
        previous = self.positions[index]
        if previous is not None and previous != value:
            uncertain = True
        self.positions[index] = value
        self.uncertain[index] |= uncertain

    def _run(self, run: TextRun) -> None:
        if self.runs:
            previous = self.runs[-1]
            if (previous.bold == run.bold and previous.italic == run.italic
                    and previous.origin == run.origin and previous.exact_source and run.exact_source
                    and previous.sources[0].page == run.sources[0].page
                    and previous.sources[0].end == run.sources[0].start):
                first, second = previous.sources[0], run.sources[0]
                self.runs[-1] = replace(previous, text=previous.text + run.text,
                                        sources=(SourceSpan(first.page, first.start, second.end),))
                return
            if (previous.bold == run.bold and previous.italic == run.italic
                    and previous.origin == run.origin and not previous.exact_source and not run.exact_source
                    and previous.sources == run.sources):
                self.runs[-1] = replace(previous, text=previous.text + run.text)
                return
        self.runs.append(run)

    def inserted(self, text: str) -> None:
        if text:
            self._run(TextRun(text))
            self.length += len(text)

    def consume(self, end: int, value: str, bold: bool = False, italic: bool = False) -> None:
        start = self.cursor
        if end < start or end > len(self.markdown):
            raise ValueError("Markdown source ranges are not ordered.")
        original = self.markdown[start:end]
        source_pieces = _slice(self.pieces, start, end, self.piece_ends)
        before = self.length
        if value == original:
            for piece in source_pieces:
                self._run(TextRun(piece.text, bold, italic, piece.origin, piece.sources, piece.exact))
        elif value:
            sources = _sources(source_pieces)
            origin: Literal["ocr", "corrected", "inserted"] = (
                "corrected" if any(piece.origin == "corrected" for piece in source_pieces)
                else "ocr" if sources else "inserted"
            )
            self._run(TextRun(value, bold, italic, origin, sources))
        self.length += len(value)
        exact = value == original
        for offset in range(end - start + 1):
            self._point(start + offset, before + offset if exact else
                        self.length if offset == end - start else before, not exact)
        self.cursor = end

    def _protect(self, raw_end: int, end: int, sources: tuple[SourceSpan, ...], reason: str) -> None:
        block_start = self.length
        raw = self.markdown[self.cursor:raw_end]
        self.consume(raw_end, raw)
        self.consume(end, "")
        self.blocks.append(Block(f"block-{len(self.blocks) + 1}", "paragraph", block_start,
                                 self.length, protected=True, sources=sources))
        self.issues.append(Review(f"unsupported-{len(self.issues) + 1}", "unsupported", "pending",
                                  raw, None, sources, block_start, self.length, details=(("reason", reason),)))

    def _gap(self, start: int, end: int) -> None:
        """Protect source text that no Markdown block covers, such as link reference definitions."""
        text = self.markdown[start:end]
        if not text.strip():
            return
        first = start + len(text) - len(text.lstrip())
        first = max(start, max(self.markdown.rfind("\n", start, first),
                               self.markdown.rfind("\r", start, first)) + 1)
        last = start + len(text.rstrip())
        while last < end and self.markdown[last] in " \t":
            last += 1
        if self.blocks:
            self.inserted("\n\n")
        self.consume(first, "")
        self._protect(last, end, _sources(_slice(self.pieces, first, last, self.piece_ends)),
                      "Markdown contains source text that is not part of a supported block.")

    def render(self) -> tuple[tuple[TextRun, ...], tuple[Block, ...], tuple[Review, ...]]:
        # Parse CR-normalized text; ``source`` maps its offsets back to the assembled Markdown.
        parsed, origin = _normalize_newlines(self.markdown)

        def source(offset: int) -> int:
            return origin[offset] if origin is not None else offset

        line_offsets = [0]
        line_offsets.extend(match.end() for match in re.finditer("\n", parsed))
        if line_offsets[-1] != len(parsed):
            line_offsets.append(len(parsed))
        tokens = MarkdownIt("commonmark").parse(parsed)
        roots = [token for token in tokens if token.level == 0 and token.map is not None]
        previous_end = 0
        for token in roots:
            start = line_offsets[token.map[0]]
            if start < previous_end:
                # Overlapping block maps are not expected; protect everything rather than guess.
                sources = _sources(self.pieces)
                self.consume(len(self.markdown), self.markdown)
                if self.markdown:
                    self.blocks.append(Block("block-1", "paragraph", 0, self.length,
                                             protected=True, sources=sources))
                    self.issues.append(Review(
                        "unsupported-1", "unsupported", "pending", self.markdown, None, sources,
                        0, self.length, details=(("reason", "Markdown block structure overlaps."),),
                    ))
                return tuple(self.runs), tuple(self.blocks), tuple(self.issues)
            previous_end = line_offsets[token.map[1]]
        previous_end = 0
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token.level != 0 or token.map is None:
                raise ValueError("Unexpected Markdown block structure.")
            end_index = index + 1
            if token.nesting == 1:
                while end_index < len(tokens) and not (tokens[end_index].level == 0
                                                        and tokens[end_index].nesting == -1):
                    end_index += 1
                if end_index == len(tokens):
                    raise ValueError("Unclosed Markdown block.")
                end_index += 1
            group = tokens[index:end_index]
            parsed_start, parsed_end = line_offsets[token.map[0]], line_offsets[token.map[1]]
            start, end = source(parsed_start), source(parsed_end)
            self._gap(previous_end, start)
            previous_end = end
            if self.blocks:
                self.inserted("\n\n")
            self.consume(start, "")
            block_start = self.length
            block_pieces = _slice(self.pieces, start, end, self.piece_ends)
            block_sources = _sources(block_pieces)
            chapter_ids = {piece.chapter for piece in block_pieces if piece.chapter is not None}
            kind: BlockKind = "paragraph"
            try:
                if "\0" in self.markdown[start:end]:
                    raise _Unsupported("Block contains a NUL character.")
                if token.type == "hr":
                    kind = "scene_break"
                    self.consume(end, "")
                else:
                    inline = [item for item in group if item.type == "inline"]
                    types = [item.type for item in group]
                    if types == ["paragraph_open", "inline", "paragraph_close"]:
                        kind = "paragraph"
                    elif types == ["blockquote_open", "paragraph_open", "inline", "paragraph_close",
                                   "blockquote_close"]:
                        kind = "quote"
                    elif types == ["heading_open", "inline", "heading_close"] and len(chapter_ids) == 1:
                        kind = "chapter"
                    elif types == ["heading_open", "inline", "heading_close"]:
                        kind = VISUAL_HEADINGS[int(token.tag[1:]) - 1]
                    else:
                        raise _Unsupported(f"Unsupported Markdown block: {token.type}.")
                    if len(inline) != 1 or not inline[0].content:
                        raise _Unsupported("Block content cannot be mapped safely.")
                    raw = parsed[parsed_start:parsed_end]
                    content = inline[0].content
                    if raw.count(content) != 1:
                        raise _Unsupported("Block content does not have a unique source mapping.")
                    content_start = parsed_start + raw.index(content)
                    prefix = parsed[parsed_start:content_start]
                    suffix = parsed[content_start + len(content):parsed_end]
                    if kind == "paragraph":
                        valid_wrapper = not prefix.strip() and not suffix.strip()
                    elif kind == "quote":
                        valid_wrapper = (re.fullmatch(r" {0,3}>[ \t]?", prefix) is not None
                                         and not suffix.strip())
                    else:
                        atx = (re.fullmatch(r" {0,3}#{1,6}[ \t]+", prefix) is not None
                               and re.fullmatch(r"[ \t]*(?:#+[ \t]*)?\n*", suffix) is not None)
                        setext = (re.fullmatch(r" {0,3}", prefix) is not None
                                  and re.fullmatch(r"[ \t]*\n {0,3}(?:=+|-+)[ \t]*\n*", suffix) is not None)
                        valid_wrapper = atx or setext
                    if not valid_wrapper:
                        raise _Unsupported("Block markup cannot be mapped safely.")
                    operations = _inline_operations(content, inline[0].children or [], content_start)
                    self.consume(source(content_start), "")
                    for op_start, op_end, value, bold, italic in operations:
                        if self.cursor != source(op_start):
                            raise ValueError("Inline source ranges are not contiguous.")
                        self.consume(source(op_end), value, bold, italic)
                    self.consume(end, "")
            except _Unsupported as exc:
                if self.cursor != start:
                    raise ValueError("Unsupported markup was detected after rendering began.") from exc
                raw_end = end
                while raw_end > start and self.markdown[raw_end - 1] in "\r\n":
                    raw_end -= 1
                self._protect(raw_end, end, block_sources, str(exc))
                index = end_index
                continue
            block = Block(f"block-{len(self.blocks) + 1}", kind, block_start, self.length,
                          sources=block_sources)
            self.blocks.append(block)
            if kind == "chapter":
                chapter_id = next(iter(chapter_ids))
                if chapter_id in self.chapter_blocks:
                    raise ValueError(f"Chapter {chapter_id}: heading spans multiple blocks.")
                self.chapter_blocks[chapter_id] = block
            index = end_index
        self._gap(previous_end, len(self.markdown))
        self.consume(len(self.markdown), "")
        return tuple(self.runs), tuple(self.blocks), tuple(self.issues)


def _source_index(book: BookText) -> dict[int, list[tuple[int, TextRun]]]:
    result: dict[int, list[tuple[int, TextRun]]] = {}
    position = 0
    for run in book.runs:
        if len(run.sources) == 1:
            result.setdefault(run.sources[0].page, []).append((position, run))
        position += len(run.text)
    return result


def _find_range(text: str, index: dict[int, list[tuple[int, TextRun]]],
                source: SourceSpan, expected: str) -> tuple[int, int] | None:
    candidates: list[tuple[int, int]] = []
    for position, run in index.get(source.page, []):
        if run.exact_source:
            current = run.sources[0]
            if current.start <= source.start and source.end <= current.end:
                start = position + source.start - current.start
                end = start + source.end - source.start
                if text[start:end] == expected:
                    candidates.append((start, end))
        elif run.sources == (source,) and run.text == expected:
            candidates.append((position, position + len(run.text)))
    return candidates[0] if len(candidates) == 1 else None


def _find_removed_boundary(book: BookText, source: SourceSpan) -> int | None:
    candidates: set[int] = set()
    position = 0
    for run in book.runs:
        if run.exact_source and run.sources[0].page == source.page:
            current = run.sources[0]
            if current.end == source.start:
                candidates.add(position + len(run.text))
            if current.start == source.end:
                candidates.add(position)
        position += len(run.text)
    return next(iter(candidates)) if len(candidates) == 1 else None


def _join_range(book: BookText, join: sqlite3.Row) -> tuple[int, int] | None:
    marker = next((marker for marker in book.markers if marker.page == join["right_page"]), None)
    if marker is None:
        return None
    left, right = join["left_fragment"], join["right_fragment"]
    prefix = left if join["status"] == "accepted" else left + "-\n\n"
    start, end = marker.position - len(prefix), marker.position + len(right)
    if start < 0 or book.text[start:end] != prefix + right:
        return None
    left_end = start + len(left) + (0 if join["status"] == "accepted" else 1)
    if not (_exact_page_range(book, start, left_end, join["left_page"])
            and _exact_page_range(book, marker.position, end, join["right_page"])):
        return None
    return start, end


def _exact_page_range(book: BookText, start: int, end: int, page: int) -> bool:
    position = start
    run_start = 0
    raw_end: int | None = None
    for run in book.runs:
        run_end = run_start + len(run.text)
        left, right = max(start, run_start), min(end, run_end)
        if left < right:
            if not run.exact_source or run.sources[0].page != page:
                return False
            source = run.sources[0]
            source_start = source.start + left - run_start
            if left != position or (raw_end is not None and source_start != raw_end):
                return False
            raw_end = source_start + right - left
            position = right
        run_start = run_end
        if position == end:
            return True
    return False


def _word_at(text: str, start: int, end: int) -> tuple[str, int, int] | None:
    def word_char(char: str) -> bool:
        return (char.isascii() and char.isalpha()) or char in "'\u2019"

    left, right = start, end
    while left and word_char(text[left - 1]):
        left -= 1
    while right < len(text) and word_char(text[right]):
        right += 1
    for match in core.WORD.finditer(text, left, right):
        if match.start() <= start and end <= match.end():
            return match.group(), start - match.start(), end - match.start()
    return None


def _same_word_context(raw: str, start: int, end: int, text: str,
                       mapped: tuple[int, int], expected: str) -> bool:
    original_word = _word_at(raw, start, end)
    current_word = _word_at(text, *mapped)
    if original_word is None or current_word is None:
        return False
    word, left, right = original_word
    return current_word[0] == word[:left] + expected + word[right:]


def classify_protected_heading(book: BookText, block_id: str,
                               kind: Literal["part", "chapter", "section"]) -> BookText:
    if kind not in ("part", "chapter", "section"):
        raise ValueError("Choose a part, chapter, or section for this heading.")
    block = next((item for item in book.blocks if item.id == block_id), None)
    if block is None or not block.protected:
        raise ValueError("The protected heading no longer exists.")
    issues = [item for item in book.reviews if item.kind == "unsupported" and item.status == "pending"
              and item.start == block.start and item.end == block.end
              and dict(item.details).get("reason") == UNCLASSIFIED_HEADING]
    if len(issues) != 1 or book.text[block.start:block.end] != issues[0].original:
        raise ValueError("This protected block is not a safely identifiable heading.")
    _, selected, _ = _range_parts(book, block.start, block.end)
    if any(run.bold or run.italic for run in selected):
        raise ValueError("The protected heading has existing formatting that cannot be converted safely.")
    renderer = _Renderer([_Piece(run.text, run.origin, run.sources, run.exact_source, chapter=0)
                          for run in selected])
    runs, blocks, unsupported = renderer.render()
    text = "".join(run.text for run in runs)
    if (unsupported or len(blocks) != 1 or blocks[0].kind != "chapter" or not text
            or any(position is None for position in renderer.positions)):
        raise ValueError("This heading contains markup that cannot be converted safely.")

    changed = resolve_as_literal(book, issues[0].id)
    changed = replace_text(changed, block.start, block.end, text)
    before, _, after = _range_parts(changed, block.start, block.start + len(text))
    changed = replace(changed, runs=before + runs + after)
    changed = set_block_kind(changed, block.id, kind)
    delta = len(text) - (block.end - block.start)
    markers = []
    for marker in book.markers:
        if block.start < marker.position < block.end:
            relative = marker.position - block.start
            mapped = renderer.positions[relative]
            if mapped is None:
                raise ValueError("A source page marker could not be mapped safely.")
            markers.append(replace(marker, position=block.start + mapped,
                                   ambiguous=marker.ambiguous or renderer.uncertain[relative]))
        elif marker.position >= block.end:
            markers.append(replace(marker, position=marker.position + delta))
        else:
            markers.append(marker)

    new_text = changed.text
    source_index = _source_index(changed)
    original_by_id = {item.id: item for item in book.reviews}
    reviews = []
    for item in changed.reviews:
        old = original_by_id[item.id]
        if item.id == issues[0].id:
            item = replace(old, status="accepted", start=block.start, end=block.start + len(text))
        elif (old.kind == "spelling" and old.status != "stale" and old.start is not None
              and old.end is not None and block.start <= old.start < old.end <= block.end
              and len(old.sources) == 1):
            expected = old.replacement if old.status == "accepted" else old.original
            mapped = _find_range(new_text, source_index, old.sources[0], expected) if expected else None
            if (expected and mapped and book.text[old.start:old.end] == expected
                    and _same_word_context(book.text, old.start, old.end, new_text, mapped, expected)):
                item = replace(old, start=mapped[0], end=mapped[1])
        reviews.append(item)
    return replace(changed, markers=tuple(markers), reviews=tuple(reviews))


def build_initial_document(db: sqlite3.Connection) -> tuple[BookText, list[str]]:
    """Build without writing; the caller must hold a stable project snapshot."""
    pages = db.execute("SELECT number, status, raw_text FROM pages ORDER BY number").fetchall()
    if not pages or any(page["status"] != "complete" or page["raw_text"] is None for page in pages):
        raise ValueError("Complete all selected pages before initializing the book.")
    if any(right["number"] != left["number"] + 1 for left, right in zip(pages, pages[1:])):
        raise ValueError("The selected page sequence has a missing page.")
    if db.execute("SELECT 1 FROM page_edits LIMIT 1").fetchone():
        raise ValueError("Existing page edits cannot be migrated into the new book document.")
    suggestions = {
        page["number"]: db.execute(
            "SELECT * FROM suggestions WHERE page_number = ? ORDER BY start, end, id", (page["number"],)
        ).fetchall() for page in pages
    }
    pieces, markers, warnings = _assemble(db, pages, suggestions)
    renderer = _Renderer(pieces)
    runs, blocks, issues = renderer.render()
    mapped_markers = []
    for marker in markers:
        position = renderer.positions[marker.position]
        if position is None:
            raise ValueError(f"Page {marker.page}: source marker could not be mapped.")
        mapped_markers.append(PageMarker(marker.page, position,
                                         marker.ambiguous or renderer.uncertain[marker.position]))
    book = BookText(runs, tuple(mapped_markers), blocks, issues)
    text = book.text
    source_index = _source_index(book)
    reviews = list(issues)
    for page in pages:
        for item in suggestions[page["number"]]:
            start, end = item["start"], item["end"]
            sources = (SourceSpan(page["number"], start, end),) if start < end else ()
            expected = item["replacement"] if item["status"] == "accepted" else item["original"]
            mapped = _find_range(text, source_index, sources[0], expected) if sources and expected else None
            status = "stale" if item["status"] == "superseded" else item["status"]
            kind = "removal" if item["replacement"] == "" and not item["no_replacement"] else "spelling"
            if kind == "removal" and item["status"] == "accepted" and sources:
                boundary = _find_removed_boundary(book, sources[0])
                mapped = (boundary, boundary) if boundary is not None else None
            if (mapped and kind == "spelling" and not _same_word_context(
                    page["raw_text"], start, end, text, mapped, expected)):
                mapped = None
            reviews.append(Review(
                f"suggestion-{item['id']}", kind, status, item["original"],
                None if item["no_replacement"] else item["replacement"], sources,
                mapped[0] if mapped else None, mapped[1] if mapped else None,
                "superseded" if status == "stale" else None,
                (("page", str(page["number"])),),
            ))
    for chapter in db.execute("SELECT * FROM chapters ORDER BY id"):
        page = next((item for item in pages if item["number"] == chapter["page_number"]), None)
        raw_offset = chapter["raw_offset"]
        sources = ((SourceSpan(page["number"], raw_offset, raw_offset + 1),)
                   if page is not None and raw_offset is not None and 0 <= raw_offset < len(page["raw_text"])
                   else ())
        block = renderer.chapter_blocks.get(chapter["id"])
        if block is None and sources and chapter["status"] != "accepted":
            candidates = [
                item for item in book.blocks
                if item.kind in ("paragraph", *VISUAL_HEADINGS) and not item.protected
                and any(source.page == sources[0].page
                        and source.start <= sources[0].start < source.end for source in item.sources)
                and " ".join(text[item.start:item.end].split()) == " ".join(chapter["title"].split())
            ]
            if len(candidates) == 1:
                block = candidates[0]
        reviews.append(Review(f"chapter-{chapter['id']}", "chapter", chapter["status"], chapter["title"],
                              None, sources, block.start if block else None, block.end if block else None, details=(
                                  ("page", str(chapter["page_number"])),
                                  ("raw_offset", "" if raw_offset is None else str(raw_offset)),
                                  ("origin", chapter["origin"]), ("default_status", chapter["default_status"]),
                                  ("source_block_id", chapter["block_id"] or ""),
                                  ("book_block_id", block.id if block else ""),
                                  *((("original_block_kind", block.kind),)
                                    if block and block.kind in VISUAL_HEADINGS else ()),
                              )))
    for join in db.execute("SELECT * FROM page_joins ORDER BY left_page"):
        mapped = _join_range(book, join)
        reviews.append(Review(f"join-{join['left_page']}", "join", join["status"],
                              join["left_fragment"] + "-" + join["right_fragment"],
                              join["left_fragment"] + join["right_fragment"], (),
                              mapped[0] if mapped else None, mapped[1] if mapped else None, details=(
                                  ("left_page", str(join["left_page"])), ("right_page", str(join["right_page"])),
                                  ("left_fragment", join["left_fragment"]), ("right_fragment", join["right_fragment"]),
                                  ("default_status", join["default_status"]),
                              )))
    for boundary in db.execute("SELECT * FROM paragraph_boundaries ORDER BY left_page"):
        reviews.append(Review(f"boundary-{boundary['left_page']}", "boundary", "accepted",
                              boundary["left_edge"] + "\n" + boundary["right_edge"], boundary["decision"],
                              (), None, None, details=(("left_page", str(boundary["left_page"])),
                                                       ("right_page", str(boundary["right_page"])),
                                                       ("left_edge", boundary["left_edge"]),
                                                       ("right_edge", boundary["right_edge"]))))
    for index, warning in enumerate(warnings):
        pair = re.match(r"^Pages (\d+)-(\d+): ", warning)
        details = (("left_page", pair[1]), ("right_page", pair[2])) if pair else ()
        reviews.append(Review(f"warning-{index + 1}", "boundary", "pending", warning, None,
                              (), None, None, details=details))
    dictionary = core.dictionary_words(db)
    return suggest_word_joins(BookText(book.runs, book.markers, book.blocks, tuple(reviews),
                                     tuple(dictionary[key] for key in sorted(dictionary)))), warnings


def _require_new_model(db: sqlite3.Connection) -> None:
    row = db.execute("SELECT value FROM metadata WHERE key = 'book_document_model'").fetchone()
    if row is None or row["value"] != "1":
        raise ValueError("This is an existing project; migration to the new book document is not available.")


def _validate_selected_pages(db: sqlite3.Connection) -> None:
    metadata = {row["key"]: row["value"] for row in db.execute(
        "SELECT key, value FROM metadata WHERE key IN ('book_document_first_page', 'book_document_last_page')"
    )}
    try:
        first = int(metadata["book_document_first_page"])
        last = int(metadata["book_document_last_page"])
    except (KeyError, ValueError) as exc:
        raise ValueError("The new project's selected page range is missing or invalid.") from exc
    numbers = [row["number"] for row in db.execute("SELECT number FROM pages ORDER BY number")]
    if (first < 1 or last < first or len(numbers) != last - first + 1
            or any(number != first + index for index, number in enumerate(numbers))):
        raise ValueError("The new project's selected page sequence is incomplete or changed.")


def initialize_project(project: Path) -> tuple[BookText, int]:
    """Initialize an explicitly opted-in project once, after its worker exits."""
    if not (project / "project.sqlite3").is_file():
        raise ValueError("The project database is missing.")
    with core.connect(project) as db:
        _require_new_model(db)
    with project_worker_lock(project):
        with core.connect(project) as db:
            db.execute("BEGIN IMMEDIATE")
            _require_new_model(db)
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'book_document'"
            ).fetchone():
                ensure_history_format(db)
                return load_document(db)
            _validate_selected_pages(db)
            book, _ = build_initial_document(db)
            create_document(db, book)
            return book, 0
