import html
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ET
import zipfile
from bisect import bisect_right
from pathlib import Path

import pypandoc

from book_document import BookText, TextRun, heading_level
from core import atomic_output, save_book_markdown


def export_book(project: Path, destination: Path, format: str) -> Path:
    if format not in {"md", "docx", "odt"} or destination.suffix.casefold() != "." + format:
        raise ValueError("Choose an MD, DOCX, or ODT filename matching the export format.")
    snapshot = save_book_markdown(project)
    if snapshot is None:
        raise ValueError("Complete all selected pages before exporting the book.")
    markdown, _ = snapshot
    with atomic_output(destination) as temporary:
        if format == "md":
            temporary.write_text(markdown, encoding="utf-8", newline="\n")
        else:
            try:
                converter = pypandoc.get_pandoc_path()
                with tempfile.TemporaryDirectory(dir=project, prefix=".convert-") as directory:
                    environment = dict(os.environ, TMP=directory, TEMP=directory, TMPDIR=directory)
                    result = subprocess.run(
                        [converter, "--sandbox", "--fail-if-warnings",
                         "--from=commonmark_x-smart-yaml_metadata_block-raw_html-raw_attribute",
                         f"--to={format}", "--standalone", f"--output={temporary.resolve()}"],
                        input=markdown, text=True, encoding="utf-8", errors="strict",
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
                        cwd=project, env=environment,
                        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                    )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ValueError(f"Could not convert the book to {format.upper()}: {exc}") from exc
            if result.returncode != 0:
                raise ValueError(f"{format.upper()} conversion failed: {result.stderr[-4000:].strip()}")
    return destination


_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_OFFICE = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
_TEXT = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
_STYLE = "urn:oasis:names:tc:opendocument:xmlns:style:1.0"
_FO = "urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0"
# "~" opens "~~~" code fences and GFM strikethrough; "|" and "^" start Pandoc pipe tables
# and superscripts. Line starts only occur at block starts because "\n" becomes "<br />".
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+.!>\-~|^])")


def _validate_document(book: BookText) -> None:
    source = book.text
    if source and not book.blocks:
        raise ValueError("The book has text without document blocks and cannot be exported safely.")
    if any(block.protected for block in book.blocks):
        raise ValueError("Resolve protected OCR markup before exporting the book.")
    previous = 0
    for index, block in enumerate(book.blocks):
        separator = source[previous:block.start]
        if separator != ("\n\n" if index else ""):
            raise ValueError("The book has unsupported spacing between blocks; export was cancelled.")
        previous = block.end
    if previous != len(source):
        raise ValueError("The book has unsupported text after its last block; export was cancelled.")
    for char in source:
        code = ord(char)
        if not (code in (9, 10, 13) or 32 <= code <= 0xD7FF
                or 0xE000 <= code <= 0xFFFD or 0x10000 <= code <= 0x10FFFF):
            raise ValueError(f"The book contains a character that cannot be exported: U+{code:04X}.")
        if char == "\r":
            raise ValueError("The book contains a carriage return that cannot be exported reliably.")


def _block_runs(book: BookText):
    ends: list[int] = []
    for run in book.runs:
        ends.append((ends[-1] if ends else 0) + len(run.text))
    for block in book.blocks:
        fragments: list[tuple[str, TextRun]] = []
        index = bisect_right(ends, block.start)
        while index < len(book.runs):
            start = ends[index - 1] if index else 0
            if start >= block.end:
                break
            run = book.runs[index]
            text = run.text[max(0, block.start - start):min(len(run.text), block.end - start)]
            if text:
                fragments.append((text, run))
            index += 1
        yield block, fragments


def _markdown(book: BookText) -> str:
    paragraphs: list[str] = []
    source = book.text
    for block, fragments in _block_runs(book):
        if block.kind == "scene_break":
            paragraphs.append("---")
            continue
        pieces: list[str] = []
        block_text = source[block.start:block.end]
        leading = block.start + len(block_text) - len(block_text.lstrip(" "))
        trailing = block.end - (len(block_text) - len(block_text.rstrip(" ")))
        position = block.start
        for text, run in fragments:
            length = len(text)
            if not block.centered:
                left = max(0, min(length, leading - position))
                right = max(left, min(length, trailing - position))
                middle = _MARKDOWN_SPECIAL.sub(r"\\\1", html.escape(text[left:right], quote=False))
                text = "&#32;" * left + middle + "&#32;" * (length - right)
            else:
                text = html.escape(text, quote=False)
            position += length
            text = text.replace("\t", "&#9;").replace("\n", "<br />")
            if run.italic:
                text = f"<em>{text}</em>"
            if run.bold:
                text = f"<strong>{text}</strong>"
            pieces.append(text)
        content = "".join(pieces)
        level = heading_level(block.kind)
        if block.centered:
            tag = f"h{level}" if level else "p"
            content = f'<{tag} style="text-align: center; white-space: pre-wrap">{content}</{tag}>'
            if block.kind == "quote":
                content = f"<blockquote>{content}</blockquote>"
        elif not content:
            content = f"<h{level}></h{level}>" if level else "<p></p>"
            if block.kind == "quote":
                content = f"<blockquote>{content}</blockquote>"
        elif level:
            content = "#" * level + " " + content
        elif block.kind == "quote":
            content = "> " + content
        paragraphs.append(content)
    return "\n\n".join(paragraphs) + ("\n" if paragraphs else "")


def _pandoc_document(book: BookText, api_version: list[int], placeholder: str) -> dict:
    blocks: list[dict] = []
    for block, fragments in _block_runs(book):
        if block.kind == "scene_break":
            blocks.append({"t": "HorizontalRule"})
            continue
        inlines: list[dict] = []
        for text, run in fragments:
            pieces = text.split("\n")
            for index, piece in enumerate(pieces):
                if index:
                    inlines.append({"t": "LineBreak"})
                if piece:
                    content = [{"t": "Str", "c": piece}]
                    if run.italic:
                        content = [{"t": "Emph", "c": content}]
                    if run.bold:
                        content = [{"t": "Strong", "c": content}]
                    inlines.extend(content)
        if not inlines:
            inlines = [{"t": "Str", "c": placeholder}]
        level = heading_level(block.kind)
        if level:
            node = {"t": "Header", "c": [level, ["", [], []], inlines]}
        else:
            node = {"t": "Para", "c": inlines}
            if block.kind == "quote":
                node = {"t": "BlockQuote", "c": [node]}
        blocks.append(node)
    return {"pandoc-api-version": api_version, "meta": {}, "blocks": blocks}


def _run_pandoc(args: list[str], input_text: str, project: Path, directory: str) -> str:
    environment = dict(os.environ, TMP=directory, TEMP=directory, TMPDIR=directory)
    try:
        result = subprocess.run(
            args, input=input_text, text=True, encoding="utf-8", errors="strict",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
            cwd=project, env=environment,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Could not run the document converter: {exc}") from exc
    if result.returncode:
        raise ValueError(f"Document conversion failed: {result.stderr[-4000:].strip()}")
    return result.stdout


def _docx_alignment(root: ET.Element, book: BookText, placeholder: str) -> None:
    paragraphs = root.findall(f"./{{{_W}}}body/{{{_W}}}p")
    if len(paragraphs) != len(book.blocks):
        raise ValueError("DOCX conversion changed the document structure; export was cancelled.")
    source = book.text
    for paragraph, block in zip(paragraphs, book.blocks):
        for run in paragraph.findall(f"{{{_W}}}r"):
            for text in list(run.findall(f"{{{_W}}}t")):
                if block.kind != "scene_break" and block.start == block.end and text.text == placeholder:
                    text.text = ""
                if text.text and "\t" in text.text:
                    index = list(run).index(text)
                    parts = text.text.split("\t")
                    text.text = parts[0]
                    for part in parts[1:]:
                        index += 1
                        run.insert(index, ET.Element(f"{{{_W}}}tab"))
                        if part:
                            index += 1
                            element = ET.Element(f"{{{_W}}}t", {"{http://www.w3.org/XML/1998/namespace}space": "preserve"})
                            element.text = part
                            run.insert(index, element)
        converted = "".join(
            (element.text or "") if element.tag == f"{{{_W}}}t"
            else "\t" if element.tag == f"{{{_W}}}tab"
            else "\n" if element.tag in (f"{{{_W}}}br", f"{{{_W}}}cr") else ""
            for element in paragraph.iter()
        )
        if converted != source[block.start:block.end]:
            raise ValueError("DOCX conversion changed the document text; export was cancelled.")
        if block.centered:
            properties = paragraph.find(f"{{{_W}}}pPr")
            if properties is None:
                properties = ET.Element(f"{{{_W}}}pPr")
                paragraph.insert(0, properties)
            alignment = properties.find(f"{{{_W}}}jc")
            if alignment is None:
                alignment = ET.SubElement(properties, f"{{{_W}}}jc")
            alignment.set(f"{{{_W}}}val", "center")


def _odt_text(element: ET.Element) -> str:
    content = [element.text or ""]
    for child in element:
        if child.tag == f"{{{_TEXT}}}s":
            content.append(" " * int(child.get(f"{{{_TEXT}}}c", "1")))
        elif child.tag == f"{{{_TEXT}}}tab":
            content.append("\t")
        elif child.tag == f"{{{_TEXT}}}line-break":
            content.append("\n")
        else:
            content.append(_odt_text(child))
        content.append(child.tail or "")
    return "".join(content)


def _odt_alignment(root: ET.Element, book: BookText, placeholder: str) -> None:
    body = root.find(f"./{{{_OFFICE}}}body/{{{_OFFICE}}}text")
    styles = root.find(f"{{{_OFFICE}}}automatic-styles")
    if body is None or styles is None:
        raise ValueError("ODT conversion produced an invalid document.")
    paragraphs = [child for child in body if child.tag in (f"{{{_TEXT}}}p", f"{{{_TEXT}}}h")]
    if len(paragraphs) != len(book.blocks):
        raise ValueError("ODT conversion changed the document structure; export was cancelled.")
    existing = {style.get(f"{{{_STYLE}}}name"): style for style in styles}
    source = book.text
    for index, (paragraph, block) in enumerate(zip(paragraphs, book.blocks)):
        if block.kind != "scene_break" and block.start == block.end and paragraph.text == placeholder:
            paragraph.text = ""
        if _odt_text(paragraph) != source[block.start:block.end]:
            raise ValueError("ODT conversion changed the document text; export was cancelled.")
        if not block.centered:
            continue
        old_name = paragraph.get(f"{{{_TEXT}}}style-name")
        if old_name in existing:
            style = ET.fromstring(ET.tostring(existing[old_name]))
        else:
            style = ET.Element(f"{{{_STYLE}}}style", {f"{{{_STYLE}}}family": "paragraph"})
            if old_name:
                style.set(f"{{{_STYLE}}}parent-style-name", old_name)
        name = f"ScanConverterCenter{index}"
        while name in existing:
            name += "_"
        style.set(f"{{{_STYLE}}}name", name)
        properties = style.find(f"{{{_STYLE}}}paragraph-properties")
        if properties is None:
            properties = ET.SubElement(style, f"{{{_STYLE}}}paragraph-properties")
        properties.set(f"{{{_FO}}}text-align", "center")
        styles.append(style)
        existing[name] = style
        paragraph.set(f"{{{_TEXT}}}style-name", name)


def _write_aligned_archive(source: Path, destination: Path, book: BookText, format: str,
                           placeholder: str) -> None:
    member = "word/document.xml" if format == "docx" else "content.xml"
    with zipfile.ZipFile(source) as incoming, zipfile.ZipFile(destination, "w") as outgoing:
        for info in incoming.infolist():
            data = incoming.read(info)
            if info.filename == member:
                try:
                    root = ET.fromstring(data)
                except ET.ParseError as exc:
                    raise ValueError(f"{format.upper()} conversion produced invalid XML: {exc}") from exc
                if format == "docx":
                    _docx_alignment(root, book, placeholder)
                else:
                    _odt_alignment(root, book, placeholder)
                data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            outgoing.writestr(info, data)
        if member not in incoming.namelist():
            raise ValueError(f"{format.upper()} conversion produced an invalid document.")


def export_document(book: BookText, project: Path, destination: Path, format: str) -> Path:
    """Export a saved whole-book snapshot without changing the project."""
    if format not in {"md", "docx", "odt"} or destination.suffix.casefold() != "." + format:
        raise ValueError("Choose an MD, DOCX, or ODT filename matching the export format.")
    _validate_document(book)
    with atomic_output(destination) as temporary:
        if format == "md":
            temporary.write_text(_markdown(book), encoding="utf-8", newline="\n")
        else:
            try:
                converter = pypandoc.get_pandoc_path()
            except OSError as exc:
                raise ValueError(f"Could not find the document converter: {exc}") from exc
            with tempfile.TemporaryDirectory(dir=project, prefix=".convert-") as directory:
                directory = str(Path(directory).resolve())
                metadata = json.loads(_run_pandoc(
                    [converter, "--from=commonmark", "--to=json"], "", project, directory
                ))
                version = metadata.get("pandoc-api-version") if isinstance(metadata, dict) else None
                if not isinstance(version, list) or not all(isinstance(item, int) for item in version):
                    raise ValueError("The document converter returned an invalid API version.")
                placeholder = f"ScanConverterEmpty{uuid.uuid4().hex}"
                document = _pandoc_document(book, version, placeholder)
                converted = Path(directory) / f"converted.{format}"
                _run_pandoc(
                    [converter, "--sandbox", "--fail-if-warnings", "--from=json", f"--to={format}",
                     "--standalone", f"--output={converted.resolve()}"],
                    json.dumps(document, ensure_ascii=False), project, directory,
                )
                _write_aligned_archive(converted, temporary, book, format, placeholder)
    return destination
