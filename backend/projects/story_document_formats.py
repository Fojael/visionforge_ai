from dataclasses import dataclass
import io
from pathlib import PurePosixPath
import re
import stat
import zlib
import zipfile

from pypdf import PdfReader
from pypdf.errors import EmptyFileError, PdfReadError, PdfStreamError


MAX_PDF_PAGES = 2000
MAX_COMIC_PAGES = 500
MAX_COMIC_PAGE_BYTES = 25 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 256
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 40 * 1024 * 1024
MAX_COMPRESSION_RATIO = 100
MAX_TEXT_CHARACTERS = 1_000_000
MAX_SOURCE_REFERENCES = 20_000
MAX_COMIC_PAGE_PIXELS = 40_000_000
_PARAGRAPH_BREAK = re.compile(r"(?:\r?\n)[ \t]*(?:\r?\n)+")
_SUPPORTED_IMAGES = {".jpg", ".jpeg", ".png", ".webp"}
_IMAGE_LIKE_EXTENSIONS = {
    ".apng",
    ".avif",
    ".bmp",
    ".gif",
    ".heic",
    ".ico",
    ".j2k",
    ".jfif",
    ".jpe",
    ".jp2",
    ".jxl",
    ".pbm",
    ".pgm",
    ".ppm",
    ".psd",
    ".svg",
    ".tif",
    ".tiff",
    ".tga",
}


class DocumentFormatError(ValueError):
    def __init__(self, code: str, detail: str, *, provenance=()):
        super().__init__(detail)
        self.code = code
        self.provenance = tuple(provenance)


@dataclass(frozen=True)
class ComicPage:
    page_number: int
    archive_entry: str
    filename: str
    mime_type: str
    data: bytes


@dataclass(frozen=True)
class DocumentText:
    text: str
    title: str
    provenance: tuple[dict, ...]
    pages: tuple[ComicPage, ...] = ()
    requires_ocr: bool = False
    warnings: tuple[str, ...] = ()


def _append_text_provenance(output, records, text, record_data, output_length):
    matches = [
        match
        for match in _PARAGRAPH_BREAK.split(text)
        if match.strip()
    ]
    cursor = 0
    for paragraph_index, paragraph in enumerate(matches, start=1):
        if len(records) >= MAX_SOURCE_REFERENCES:
            raise DocumentFormatError(
                "provenance_limit",
                "The document contains too many source paragraphs to import safely.",
            )
        source_position = text.find(paragraph, cursor)
        if source_position < 0:
            source_position = cursor
        normalized = paragraph.strip()
        if output:
            output.append("\n\n")
            output_length += 2
        start = output_length
        output.append(normalized)
        end = start + len(normalized)
        output_length = end
        records.append(
            {
                **record_data,
                "paragraph_index": paragraph_index,
                "source_position": source_position,
                "source_position_end": source_position + len(paragraph),
                "text_start": start,
                "text_end": end,
            }
        )
        cursor = source_position + len(paragraph)
    if output_length > MAX_TEXT_CHARACTERS:
        raise DocumentFormatError(
            "story_text_too_large",
            "Extracted story text exceeds the supported size.",
        )
    return output_length


def _pdf_chapters(reader):
    chapters = []

    def collect(items):
        for item in items:
            if isinstance(item, list):
                collect(item)
                continue
            title = str(getattr(item, "title", "") or "").strip()
            if not title:
                continue
            try:
                page_number = reader.get_destination_page_number(item) + 1
            except (PdfReadError, ValueError, TypeError):
                continue
            if page_number > 0:
                chapters.append((page_number, title[:255]))

    try:
        collect(reader.outline)
    except (PdfReadError, ValueError, TypeError):
        return []
    return sorted(chapters, key=lambda chapter: chapter[0])


def extract_pdf(payload):
    try:
        reader = PdfReader(io.BytesIO(payload), strict=True)
        if reader.is_encrypted:
            raise DocumentFormatError(
                "encrypted_pdf",
                "Password-protected PDF files are not supported.",
            )
        page_count = len(reader.pages)
        if page_count > MAX_PDF_PAGES:
            raise DocumentFormatError(
                "document_page_limit",
                "The PDF contains too many pages to import safely.",
            )
        chapters = _pdf_chapters(reader)
        document_title = str(getattr(reader.metadata, "title", "") or "")[:160]
        output = []
        provenance = []
        output_length = 0
        unreadable_pages = []
        active_chapter_index = -1
        for page_number, page in enumerate(reader.pages, start=1):
            while (
                active_chapter_index + 1 < len(chapters)
                and chapters[active_chapter_index + 1][0] <= page_number
            ):
                active_chapter_index += 1
            if active_chapter_index >= 0:
                chapter_number = active_chapter_index + 1
                chapter_title = chapters[active_chapter_index][1]
            else:
                chapter_number = None
                chapter_title = ""
            page_text = page.extract_text() or ""
            if not page_text.strip():
                unreadable_pages.append(page_number)
                continue
            output_length = _append_text_provenance(
                output,
                provenance,
                page_text,
                {
                    "page_number": page_number,
                    "chapter_number": chapter_number,
                    "chapter_title": chapter_title,
                    "source_format": "pdf",
                },
                output_length,
            )
        text = "".join(output)
        if not text.strip():
            return DocumentText(
                text="",
                title=document_title,
                provenance=tuple(provenance),
                requires_ocr=True,
                warnings=("ocr_required",),
            )
        warnings = ("ocr_required_pages",) if unreadable_pages else ()
        if unreadable_pages:
            provenance = list(provenance)
            provenance.extend(
                {
                    "page_number": page_number,
                    "chapter_number": None,
                    "chapter_title": "",
                    "source_format": "pdf",
                    "ocr_required": True,
                }
                for page_number in unreadable_pages
            )
        return DocumentText(
            text=text,
            title=document_title,
            provenance=tuple(provenance),
            requires_ocr=bool(unreadable_pages),
            warnings=warnings,
        )
    except DocumentFormatError:
        raise
    except (
        PdfReadError,
        PdfStreamError,
        EmptyFileError,
        OSError,
        ValueError,
        KeyError,
        IndexError,
    ) as exc:
        raise DocumentFormatError(
            "invalid_pdf",
            "The PDF is damaged or has an unsupported structure.",
        ) from exc


def _natural_page_key(path):
    return tuple(
        int(part) if part.isdigit() else part.casefold()
        for part in re.split(r"(\d+)", path)
    )


def _image_mime_and_dimensions(filename, payload):
    extension = PurePosixPath(filename).suffix.lower()
    if extension not in _SUPPORTED_IMAGES:
        if extension in _IMAGE_LIKE_EXTENSIONS:
            raise DocumentFormatError(
                "unsupported_page_image_format",
                "A comic page uses an unsupported image format.",
            )
        return None

    if extension == ".png":
        if not payload.startswith(b"\x89PNG\r\n\x1a\n"):
            raise DocumentFormatError(
                "invalid_comic_image",
                "A PNG page has an invalid signature.",
            )
        offset = 8
        saw_header = False
        saw_data = False
        saw_end = False
        while offset + 12 <= len(payload):
            length = int.from_bytes(payload[offset : offset + 4], "big")
            end = offset + 12 + length
            if end > len(payload):
                break
            chunk_type = payload[offset + 4 : offset + 8]
            chunk_data = payload[offset + 8 : offset + 8 + length]
            expected_crc = int.from_bytes(payload[offset + 8 + length : end], "big")
            if zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF != expected_crc:
                raise DocumentFormatError(
                    "invalid_comic_image",
                    "A PNG page contains a corrupt chunk.",
                )
            if chunk_type == b"IHDR":
                if length != 13:
                    break
                width = int.from_bytes(chunk_data[:4], "big")
                height = int.from_bytes(chunk_data[4:8], "big")
                if (
                    not width
                    or not height
                    or width * height > MAX_COMIC_PAGE_PIXELS
                ):
                    raise DocumentFormatError(
                        "invalid_comic_image",
                        "A PNG page has invalid or excessive dimensions.",
                    )
                saw_header = True
            if chunk_type == b"IDAT":
                saw_data = True
            if chunk_type == b"IEND":
                saw_end = length == 0 and end == len(payload)
                break
            offset = end
        if not saw_header or not saw_data or not saw_end:
            raise DocumentFormatError(
                "invalid_comic_image",
                "A PNG page is truncated or malformed.",
            )
        return "image/png"

    if extension in {".jpg", ".jpeg"}:
        if not (payload.startswith(b"\xff\xd8\xff") and payload.endswith(b"\xff\xd9")):
            raise DocumentFormatError(
                "invalid_comic_image",
                "A JPEG page is truncated or malformed.",
            )
        dimensions = _jpeg_dimensions(payload)
        if dimensions is None or dimensions[0] * dimensions[1] > MAX_COMIC_PAGE_PIXELS:
            raise DocumentFormatError(
                "invalid_comic_image",
                "A JPEG page has invalid or excessive dimensions.",
            )
        return "image/jpeg"

    if (
        len(payload) < 20
        or payload[:4] != b"RIFF"
        or payload[8:12] != b"WEBP"
        or int.from_bytes(payload[4:8], "little") + 8 != len(payload)
    ):
        raise DocumentFormatError(
            "invalid_comic_image",
            "A WebP page is truncated or malformed.",
        )
    return "image/webp"


def _jpeg_dimensions(payload):
    offset = 2
    sof_markers = {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
    while offset + 4 <= len(payload):
        if payload[offset] != 0xFF:
            return None
        while offset < len(payload) and payload[offset] == 0xFF:
            offset += 1
        if offset >= len(payload):
            return None
        marker = payload[offset]
        offset += 1
        if marker in {0xD8, 0xD9} or 0xD0 <= marker <= 0xD7 or marker == 0x01:
            continue
        if offset + 2 > len(payload):
            return None
        segment_length = int.from_bytes(payload[offset : offset + 2], "big")
        if segment_length < 2 or offset + segment_length > len(payload):
            return None
        if marker in sof_markers:
            if segment_length < 7:
                return None
            height = int.from_bytes(payload[offset + 3 : offset + 5], "big")
            width = int.from_bytes(payload[offset + 5 : offset + 7], "big")
            if not width or not height:
                return None
            return width, height
        offset += segment_length
    return None


def extract_cbz(payload, *, include_page_bytes=True):
    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
    except (OSError, zipfile.BadZipFile) as exc:
        raise DocumentFormatError(
            "invalid_comic_archive",
            "The CBZ archive is invalid.",
        ) from exc

    pages = []
    with archive:
        entries = archive.infolist()
        if len(entries) > MAX_ARCHIVE_ENTRIES:
            raise DocumentFormatError(
                "archive_entry_limit",
                "The CBZ contains too many archive entries.",
            )
        total_size = sum(entry.file_size for entry in entries)
        if total_size > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
            raise DocumentFormatError(
                "archive_size_limit",
                "The CBZ expands beyond the supported size.",
            )
        entry_names = set()
        for entry in entries:
            name = entry.filename
            path = PurePosixPath(name)
            mode = entry.external_attr >> 16
            if (
                not name
                or name in entry_names
                or "\x00" in name
                or "\\" in name
                or path.is_absolute()
                or ".." in path.parts
                or stat.S_ISLNK(mode)
                or entry.flag_bits & 0x1
            ):
                raise DocumentFormatError(
                    "unsafe_comic_archive",
                    "The CBZ contains an unsafe or encrypted archive entry.",
                )
            entry_names.add(name)
            if entry.is_dir():
                continue
            if entry.file_size and (
                entry.compress_size == 0
                or entry.file_size > entry.compress_size * MAX_COMPRESSION_RATIO
            ):
                raise DocumentFormatError(
                    "archive_compression_limit",
                    "A CBZ entry exceeds the safe compression ratio.",
                )
            suffix = path.suffix.lower()
            if suffix in _IMAGE_LIKE_EXTENSIONS:
                raise DocumentFormatError(
                    "unsupported_page_image_format",
                    "A comic page uses an unsupported image format.",
                )
            if suffix not in _SUPPORTED_IMAGES:
                continue
            if entry.file_size <= 0 or entry.file_size > MAX_COMIC_PAGE_BYTES:
                raise DocumentFormatError(
                    "comic_page_size_limit",
                    "A comic page is empty or exceeds the supported size.",
                )
            try:
                page_data = archive.read(entry)
            except (
                OSError,
                RuntimeError,
                zipfile.BadZipFile,
                NotImplementedError,
                zlib.error,
                EOFError,
            ) as exc:
                raise DocumentFormatError(
                    "invalid_comic_image",
                    "A comic page could not be read from the archive.",
                ) from exc
            if len(page_data) != entry.file_size:
                raise DocumentFormatError(
                    "invalid_comic_image",
                    "A comic page size does not match its archive metadata.",
                )
            mime_type = _image_mime_and_dimensions(name, page_data)
            pages.append(
                ComicPage(
                    page_number=0,
                    archive_entry=name,
                    filename=path.name,
                    mime_type=mime_type,
                    data=page_data if include_page_bytes else b"",
                )
            )

    pages.sort(key=lambda page: _natural_page_key(page.archive_entry))
    if not pages:
        raise DocumentFormatError(
            "no_comic_pages",
            "The CBZ contains no supported comic page images.",
        )
    if len(pages) > MAX_COMIC_PAGES:
        raise DocumentFormatError(
            "comic_page_limit",
            "The CBZ contains too many pages to import safely.",
        )
    ordered_pages = tuple(
        ComicPage(
            page_number=index,
            archive_entry=page.archive_entry,
            filename=page.filename,
            mime_type=page.mime_type,
            data=page.data,
        )
        for index, page in enumerate(pages, start=1)
    )
    provenance = tuple(
        {
            "page_number": page.page_number,
            "archive_entry": page.archive_entry,
            "source_format": "cbz",
            "ocr_required": True,
        }
        for page in ordered_pages
    )
    return DocumentText(
        text="",
        title="",
        provenance=provenance,
        pages=ordered_pages,
        requires_ocr=True,
        warnings=("ocr_required",),
    )
