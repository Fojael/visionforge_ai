from dataclasses import dataclass
from html.parser import HTMLParser
import hashlib
import io
import posixpath
import re
import zipfile
from xml.etree import ElementTree

from .story_document_formats import (
    DocumentFormatError,
    extract_cbz,
    extract_pdf,
    _append_text_provenance,
)

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 256
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 40 * 1024 * 1024
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
MAX_STORY_CHARACTERS = 1_000_000
MAX_SOURCE_REFERENCES = 20_000
_BLOCK_TAGS = {
    "address",
    "article",
    "blockquote",
    "br",
    "div",
    "h1",
    "h2",
    "h3",
    "li",
    "p",
    "section",
}


class StoryImportError(ValueError):
    def __init__(self, code: str, detail: str, *, provenance=()) -> None:
        super().__init__(detail)
        self.code = code
        self.provenance = tuple(provenance)


@dataclass(frozen=True)
class ExtractedStory:
    text: str
    title: str
    filename: str
    source_type: str
    sha256: str
    provenance: tuple[dict, ...] = ()
    pages: tuple = ()
    requires_ocr: bool = False
    warnings: tuple[str, ...] = ()


class _TextExtractor(HTMLParser):
    _ignored_tags = {"head", "script", "style", "svg"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.heading_parts = []
        self.in_heading = False
        self.ignored_depth = 0

    def handle_starttag(self, tag, _attrs):
        if tag.lower() in self._ignored_tags:
            self.ignored_depth += 1
            return
        if self.ignored_depth:
            return
        self.in_heading = tag.lower() in {"h1", "h2"}
        if tag.lower() in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag.lower() in self._ignored_tags:
            self.ignored_depth = max(0, self.ignored_depth - 1)
            return
        if self.ignored_depth:
            return
        if tag.lower() in {"h1", "h2"}:
            self.in_heading = False
        if tag.lower() in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.ignored_depth:
            self.parts.append(data)
            if self.in_heading:
                self.heading_parts.append(data)


def _safe_filename(filename):
    name = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
    if not name or name in {".", ".."}:
        raise StoryImportError("invalid_story_file", "The uploaded file name is invalid.")
    return name[:255]


def _decode_text(payload):
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise StoryImportError(
            "invalid_story_file",
            "Text files must use UTF-8 encoding.",
        ) from exc
    return _validate_story_text(text)


def _plain_text_provenance(text):
    references = []
    for paragraph_index, match in enumerate(
        re.finditer(r"\S.*?(?=(?:\r?\n)[ \t]*(?:\r?\n)|\Z)", text, re.S),
        start=1,
    ):
        if paragraph_index > MAX_SOURCE_REFERENCES:
            raise StoryImportError(
                "provenance_limit",
                "The document contains too many source paragraphs to import safely.",
            )
        references.append(
            {
                "page_number": None,
                "chapter_number": None,
                "chapter_title": "",
                "paragraph_index": paragraph_index,
                "source_position": match.start(),
                "source_position_end": match.end(),
                "text_start": match.start(),
                "text_end": match.end(),
                "source_format": "text",
            }
        )
    return tuple(references)


def _validate_story_text(text):
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if len(normalized) > MAX_STORY_CHARACTERS:
        raise StoryImportError(
            "story_text_too_large",
            "Extracted story text exceeds the supported size.",
        )
    if not normalized.strip():
        raise StoryImportError(
            "story_text_unavailable",
            "No readable story text was found in the uploaded file.",
        )
    return normalized


def _read_archive_document(archive, path):
    info = archive.getinfo(path)
    if info.file_size > MAX_DOCUMENT_BYTES:
        raise StoryImportError(
            "invalid_story_file",
            "An EPUB package document exceeds the supported size.",
        )
    return archive.read(path)


def _read_epub(payload):
    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
    except (OSError, zipfile.BadZipFile) as exc:
        raise StoryImportError(
            "invalid_story_file",
            "The EPUB archive is invalid.",
        ) from exc

    with archive:
        entries = archive.infolist()
        if len(entries) > MAX_ARCHIVE_ENTRIES:
            raise StoryImportError(
                "invalid_story_file",
                "The EPUB contains too many archive entries.",
            )
        total_size = sum(entry.file_size for entry in entries)
        if total_size > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
            raise StoryImportError(
                "invalid_story_file",
                "The EPUB expands beyond the supported size.",
            )
        if any(
            entry.file_size > 0
            and (entry.compress_size == 0 or entry.file_size > entry.compress_size * 100)
            for entry in entries
        ):
            raise StoryImportError(
                "invalid_story_file",
                "The EPUB contains an unsafe compression ratio.",
            )
        names = {entry.filename for entry in entries}
        if "META-INF/container.xml" not in names:
            raise StoryImportError(
                "invalid_story_file",
                "The EPUB package document is missing.",
            )

        try:
            container = ElementTree.fromstring(
                _read_archive_document(archive, "META-INF/container.xml")
            )
            rootfile = next(
                element
                for element in container.iter()
                if element.tag.rsplit("}", 1)[-1] == "rootfile"
                and element.attrib.get("full-path")
            )
            package_path = rootfile.attrib["full-path"]
            if (
                package_path.startswith(("/", "\\"))
                or "\\" in package_path
                or ".." in package_path.split("/")
                or package_path not in names
            ):
                raise ValueError("Unsafe EPUB package path.")
            package = ElementTree.fromstring(
                _read_archive_document(archive, package_path)
            )
            package_directory = posixpath.dirname(package_path)
            manifest = {}
            for item in package.iter():
                if item.tag.rsplit("}", 1)[-1] != "item":
                    continue
                item_id = item.attrib.get("id")
                href = item.attrib.get("href")
                media_type = item.attrib.get("media-type", "").lower()
                if item_id and href and media_type in {
                    "application/xhtml+xml",
                    "text/html",
                }:
                    if (
                        href.startswith(("/", "\\"))
                        or "\\" in href
                        or ".." in href.split("/")
                    ):
                        raise ValueError("Unsafe EPUB document path.")
                    document_path = posixpath.normpath(
                        posixpath.join(package_directory, href)
                    )
                    if document_path not in names:
                        raise ValueError("Missing EPUB content document.")
                    manifest[item_id] = document_path

            spine_items = [
                element.attrib.get("idref")
                for element in package.iter()
                if element.tag.rsplit("}", 1)[-1] == "itemref"
            ]
            title = next(
                (
                    (element.text or "").strip()
                    for element in package.iter()
                    if element.tag.rsplit("}", 1)[-1] == "title"
                    and (element.text or "").strip()
                ),
                "",
            )
        except (
            ElementTree.ParseError,
            KeyError,
            StopIteration,
            ValueError,
            zipfile.BadZipFile,
        ) as exc:
            raise StoryImportError(
                "invalid_story_file",
                "The EPUB package structure is invalid.",
            ) from exc

        extracted = []
        provenance = []
        bytes_read = 0
        chapter_number = 0
        output_length = 0
        for item_id in spine_items:
            document_path = manifest.get(item_id)
            if document_path is None:
                continue
            info = archive.getinfo(document_path)
            if info.file_size > MAX_DOCUMENT_BYTES:
                raise StoryImportError(
                    "invalid_story_file",
                    "An EPUB content document exceeds the supported size.",
                )
            bytes_read += info.file_size
            if bytes_read > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                raise StoryImportError(
                    "invalid_story_file",
                    "EPUB content exceeds the supported size.",
                )
            try:
                parser = _TextExtractor()
                parser.feed(archive.read(document_path).decode("utf-8-sig"))
                parser.close()
            except (UnicodeDecodeError, ValueError) as exc:
                raise StoryImportError(
                    "invalid_story_file",
                    "An EPUB content document is not valid UTF-8 HTML.",
                ) from exc
            chapter_text = "".join(parser.parts)
            if not chapter_text.strip():
                continue
            chapter_number += 1
            chapter_title = " ".join(
                "".join(parser.heading_parts).split()
            ) or f"Chapter {chapter_number}"
            try:
                output_length = _append_text_provenance(
                    extracted,
                    provenance,
                    chapter_text,
                    {
                        "page_number": None,
                        "chapter_number": chapter_number,
                        "chapter_title": chapter_title[:255],
                        "source_format": "epub",
                    },
                    output_length,
                )
            except DocumentFormatError as exc:
                raise StoryImportError(exc.code, str(exc)) from exc

    story_text = _validate_story_text("".join(extracted))
    return story_text, title, tuple(provenance)


def extract_story(filename, payload, *, include_page_bytes=True):
    safe_name = _safe_filename(filename)
    if not isinstance(payload, bytes):
        raise TypeError("Story source payload must be bytes.")
    if len(payload) > MAX_UPLOAD_BYTES:
        raise StoryImportError(
            "story_file_too_large",
            "The uploaded file exceeds the 10 MiB limit.",
        )

    extension = safe_name.rsplit(".", 1)[-1].lower() if "." in safe_name else ""
    provenance = ()
    pages = ()
    requires_ocr = False
    warnings = ()
    if extension == "txt":
        story_text = _decode_text(payload)
        title = ""
        source_type = "text"
        provenance = _plain_text_provenance(story_text)
    elif extension == "epub":
        story_text, title, provenance = _read_epub(payload)
        source_type = "epub"
    elif extension == "pdf":
        try:
            document = extract_pdf(payload)
        except DocumentFormatError as exc:
            raise StoryImportError(
                exc.code,
                str(exc),
                provenance=exc.provenance,
            ) from exc
        story_text = document.text
        title = document.title
        source_type = "pdf"
        provenance = document.provenance
        requires_ocr = document.requires_ocr
        warnings = document.warnings
    elif extension == "cbz":
        try:
            document = extract_cbz(
                payload,
                include_page_bytes=include_page_bytes,
            )
        except DocumentFormatError as exc:
            raise StoryImportError(
                exc.code,
                str(exc),
                provenance=exc.provenance,
            ) from exc
        story_text = document.text
        title = document.title
        source_type = "cbz"
        provenance = document.provenance
        pages = document.pages
        requires_ocr = document.requires_ocr
        warnings = document.warnings
    else:
        raise StoryImportError(
            "unsupported_story_format",
            "This file format is not supported by the installed local importers.",
        )

    return ExtractedStory(
        text=story_text,
        title=title[:160],
        filename=safe_name,
        source_type=source_type,
        sha256=hashlib.sha256(payload).hexdigest(),
        provenance=provenance,
        pages=pages,
        requires_ocr=requires_ocr,
        warnings=warnings,
    )
