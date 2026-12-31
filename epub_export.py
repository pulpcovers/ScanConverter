"""Export an immutable whole-book snapshot as a local EPUB 3 publication."""

import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
import xml.etree.ElementTree as ET

import langcodes

from book_document import Block, BookText, TextRun, heading_level
from book_exports import _block_runs, _validate_document
from core import atomic_output
from publication_metadata import PublicationMetadata, validate_cover

_XHTML = "http://www.w3.org/1999/xhtml"
_EPUB = "http://www.idpf.org/2007/ops"
_OPF = "http://www.idpf.org/2007/opf"
_DC = "http://purl.org/dc/elements/1.1/"
_LANGUAGE = re.compile(r"[A-Za-z0-9]{1,8}(?:-[A-Za-z0-9]{1,8})*\Z")
_DATE = re.compile(r"([0-9]{4})(?:-([0-9]{2})(?:-([0-9]{2}))?)?\Z")


def _xml_text(value: str, label: str) -> None:
    for char in value:
        code = ord(char)
        if code == 13:
            raise ValueError(f"{label} contains a carriage return that cannot be preserved in EPUB.")
        if not (code in (9, 10, 13) or 32 <= code <= 0xD7FF
                or 0xE000 <= code <= 0xFFFD or 0x10000 <= code <= 0x10FFFF):
            raise ValueError(f"{label} contains a character that cannot be included in EPUB: U+{code:04X}.")


def validate_epub_metadata(metadata: PublicationMetadata) -> None:
    if not metadata.title.strip():
        raise ValueError("Enter a book title in Book metadata before exporting EPUB.")
    if (not _LANGUAGE.fullmatch(metadata.language)
            or not langcodes.tag_is_valid(metadata.language)):
        raise ValueError("Enter a valid BCP 47 language tag, such as en or en-US, in Book metadata.")
    if any(not item.strip() for item in metadata.authors):
        raise ValueError("Author entries must not be empty.")
    if any(not item.strip() for item in metadata.subjects):
        raise ValueError("Subject entries must not be empty.")
    if metadata.publication_date:
        match = _DATE.fullmatch(metadata.publication_date)
        if match is None:
            raise ValueError("Publication date must be YYYY, YYYY-MM, or YYYY-MM-DD for EPUB.")
        try:
            date(int(match[1]), int(match[2] or 1), int(match[3] or 1))
        except ValueError as exc:
            raise ValueError("Publication date is not a valid calendar date.") from exc
    for label, value in (
            ("Title", metadata.title), ("Language", metadata.language), ("Publisher", metadata.publisher),
            ("Publication date", metadata.publication_date), ("Description", metadata.description),
            ("Rights", metadata.rights), ("Identifier", metadata.identifier),
            *(("Author", author) for author in metadata.authors),
            *(("Subject", subject) for subject in metadata.subjects)):
        _xml_text(value, label)


@dataclass
class _Navigation:
    level: int
    title: str
    href: str
    children: list["_Navigation"] = field(default_factory=list)


def _html(title: str, language: str, *,
          navigation: bool = False) -> tuple[ET.Element, ET.Element, ET.Element]:
    attributes = {"xmlns": _XHTML, "xml:lang": language, "lang": language}
    if navigation:
        attributes["xmlns:epub"] = _EPUB
    root = ET.Element("html", attributes)
    head = ET.SubElement(root, "head")
    ET.SubElement(head, "title").text = title
    return root, head, ET.SubElement(root, "body")


def _html_bytes(root: ET.Element) -> bytes:
    return (b'<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
            + ET.tostring(root, encoding="utf-8"))


def _append_text(element: ET.Element, text: str) -> None:
    if len(element):
        last = element[-1]
        last.tail = (last.tail or "") + text
    else:
        element.text = (element.text or "") + text


def _write_block(body: ET.Element, index: int, block: Block, fragments: list[tuple[str, TextRun]]) -> None:
    if block.kind == "scene_break":
        ET.SubElement(body, "hr")
        return
    level = heading_level(block.kind)
    if block.kind == "quote":
        body = ET.SubElement(body, "blockquote")
    element = ET.SubElement(body, f"h{level}" if level else "p")
    if level:
        element.set("id", f"heading-{index + 1}")
    if block.centered:
        element.set("class", "centered")
    for text, run in fragments:
        current = element
        if run.bold:
            current = ET.SubElement(current, "strong")
        if run.italic:
            current = ET.SubElement(current, "em")
        _append_text(current, text)


def _navigation(roots: list[_Navigation], title: str, language: str) -> bytes:
    root, _, body = _html(title, language, navigation=True)
    nav = ET.SubElement(body, "nav", {"epub:type": "toc", "id": "toc"})
    ET.SubElement(nav, "h1").text = "Contents"

    def entries(parent: ET.Element, nodes: list[_Navigation]) -> None:
        ordered = ET.SubElement(parent, "ol")
        for node in nodes:
            item = ET.SubElement(ordered, "li")
            ET.SubElement(item, "a", {"href": node.href}).text = node.title
            if node.children:
                entries(item, node.children)

    entries(nav, roots)
    return _html_bytes(root)


def _package(metadata: PublicationMetadata, identifier: str, filenames: list[str]) -> bytes:
    root = ET.Element("package", {"xmlns": _OPF, "xmlns:dc": _DC,
                                  "version": "3.0", "unique-identifier": "publication-id"})
    meta = ET.SubElement(root, "metadata")
    ET.SubElement(meta, "dc:identifier", {"id": "publication-id"}).text = identifier
    ET.SubElement(meta, "dc:title").text = metadata.title
    ET.SubElement(meta, "dc:language").text = metadata.language
    for author in metadata.authors:
        ET.SubElement(meta, "dc:creator").text = author
    for tag, value in (("publisher", metadata.publisher), ("date", metadata.publication_date),
                       ("description", metadata.description), ("rights", metadata.rights)):
        if value:
            ET.SubElement(meta, f"dc:{tag}").text = value
    for subject in metadata.subjects:
        ET.SubElement(meta, "dc:subject").text = subject
    ET.SubElement(meta, "meta", {"property": "dcterms:modified"}).text = (
        datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    manifest = ET.SubElement(root, "manifest")
    ET.SubElement(manifest, "item", {"id": "nav", "href": "nav.xhtml",
                                    "media-type": "application/xhtml+xml", "properties": "nav"})
    ET.SubElement(manifest, "item", {"id": "style", "href": "style.css", "media-type": "text/css"})
    if metadata.cover is not None:
        extension = "png" if metadata.cover.media_type == "image/png" else "jpg"
        ET.SubElement(manifest, "item", {"id": "cover-image", "href": f"images/cover.{extension}",
                                        "media-type": metadata.cover.media_type, "properties": "cover-image"})
        ET.SubElement(manifest, "item", {"id": "cover-page", "href": "cover.xhtml",
                                        "media-type": "application/xhtml+xml"})
    for index, filename in enumerate(filenames):
        ET.SubElement(manifest, "item", {"id": f"content-{index + 1}", "href": filename,
                                        "media-type": "application/xhtml+xml"})
    spine = ET.SubElement(root, "spine")
    if metadata.cover is not None:
        ET.SubElement(spine, "itemref", {"idref": "cover-page"})
    for index in range(len(filenames)):
        ET.SubElement(spine, "itemref", {"idref": f"content-{index + 1}"})
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def export_epub(book: BookText, metadata: PublicationMetadata, identifier: str, destination: Path) -> Path:
    if destination.suffix.casefold() != ".epub":
        raise ValueError("Choose an EPUB filename.")
    _validate_document(book)
    validate_epub_metadata(metadata)
    if not identifier.strip():
        raise ValueError("An EPUB identifier is required.")
    _xml_text(identifier, "Identifier")
    if metadata.cover is not None:
        validate_cover(metadata.cover)
    source = book.text
    sections: list[list[tuple[int, Block, list[tuple[str, TextRun]]]]] = [[]]
    roots: list[_Navigation] = []
    stack: list[_Navigation] = []
    for index, (block, fragments) in enumerate(_block_runs(book)):
        level = {"part": 1, "chapter": 2, "section": 3}.get(block.kind)
        if heading_level(block.kind) and not source[block.start:block.end].strip():
            raise ValueError(f"An empty {block.kind} heading cannot be used for EPUB navigation.")
        if block.kind in ("part", "chapter") and sections[-1]:
            sections.append([])
        sections[-1].append((index, block, fragments))
        if level:
            href = f"text/section-{len(sections):04}.xhtml#heading-{index + 1}"
            node = _Navigation(level, " ".join(source[block.start:block.end].split()), href)
            while stack and stack[-1].level >= level:
                stack.pop()
            (stack[-1].children if stack else roots).append(node)
            stack.append(node)
    filenames = [f"text/section-{number:04}.xhtml" for number in range(1, len(sections) + 1)]
    if not roots:
        roots.append(_Navigation(1, metadata.title, filenames[0]))
    elif sections[0] and sections[0][0][1].kind not in ("part", "chapter", "section"):
        roots.insert(0, _Navigation(1, "Beginning", filenames[0]))
    container = ET.Element("container", {"xmlns": "urn:oasis:names:tc:opendocument:xmlns:container",
                                         "version": "1.0"})
    rootfiles = ET.SubElement(container, "rootfiles")
    ET.SubElement(rootfiles, "rootfile", {"full-path": "EPUB/package.opf",
                                          "media-type": "application/oebps-package+xml"})
    css = (b"p, h1, h2, h3, h4, h5, h6 { white-space: pre-wrap; }\n"
           b".centered { text-align: center; }\n"
           b"blockquote { margin-left: 2em; margin-right: 2em; }\n"
           b".cover { text-align: center; }\n"
           b".cover img { max-width: 100%; height: auto; }\n")
    with atomic_output(destination) as temporary:
        with zipfile.ZipFile(temporary, "w") as archive:
            archive.writestr("mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
            archive.writestr("META-INF/container.xml", ET.tostring(container, encoding="utf-8",
                                                                   xml_declaration=True),
                             compress_type=zipfile.ZIP_DEFLATED)
            archive.writestr("EPUB/package.opf", _package(metadata, identifier, filenames),
                             compress_type=zipfile.ZIP_DEFLATED)
            archive.writestr("EPUB/nav.xhtml", _navigation(roots, metadata.title, metadata.language),
                             compress_type=zipfile.ZIP_DEFLATED)
            archive.writestr("EPUB/style.css", css, compress_type=zipfile.ZIP_DEFLATED)
            if metadata.cover is not None:
                extension = "png" if metadata.cover.media_type == "image/png" else "jpg"
                cover, head, body = _html(metadata.title, metadata.language)
                ET.SubElement(head, "link", {"rel": "stylesheet", "type": "text/css", "href": "style.css"})
                body.set("class", "cover")
                ET.SubElement(body, "img", {"src": f"images/cover.{extension}",
                                            "alt": f"Cover: {metadata.title}"})
                archive.writestr("EPUB/cover.xhtml", _html_bytes(cover), compress_type=zipfile.ZIP_DEFLATED)
                archive.writestr(f"EPUB/images/cover.{extension}", metadata.cover.data,
                                 compress_type=zipfile.ZIP_DEFLATED)
            for filename, blocks in zip(filenames, sections):
                title = next((" ".join(source[block.start:block.end].split()) for _, block, _ in blocks
                              if block.kind in ("part", "chapter")), metadata.title)
                document, head, body = _html(title, metadata.language)
                ET.SubElement(head, "link", {"rel": "stylesheet", "type": "text/css", "href": "../style.css"})
                for index, block, fragments in blocks:
                    _write_block(body, index, block, fragments)
                archive.writestr(f"EPUB/{filename}", _html_bytes(document), compress_type=zipfile.ZIP_DEFLATED)
    return destination
