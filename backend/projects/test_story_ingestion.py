import io
import struct
import unittest
import zipfile
import zlib
from unittest.mock import patch

from projects.story_ingestion import (
    StoryImportError,
    extract_story,
)
from pypdf import PdfWriter


def _chunk(kind, payload):
    return (
        len(payload).to_bytes(4, "big")
        + kind
        + payload
        + (zlib.crc32(kind + payload) & 0xFFFFFFFF).to_bytes(4, "big")
    )


def _png_pixel():
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00\xff"))
        + _chunk(b"IEND", b"")
    )


def _pdf_with_text(text):
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 40 100 Td ({escaped}) Tj ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length "
        + str(len(stream)).encode("ascii")
        + b" >>\nstream\n"
        + stream
        + b"\nendstream",
    ]
    output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(f"{index} 0 obj\n".encode("ascii"))
        output.extend(obj)
        output.extend(b"\nendobj\n")
    xref_offset = len(output)
    output.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    output.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(output)


def _cbz_bytes(entries):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in entries:
            archive.writestr(name, payload)
    return output.getvalue()


def _epub_bytes():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr(
            "META-INF/container.xml",
            (
                '<container xmlns="urn:oasis:names:tc:opendocument:'
                'xmlns:container"><rootfiles><rootfile '
                'full-path="OEBPS/book.opf" '
                'media-type="application/oebps-package+xml"/>'
                "</rootfiles></container>"
            ),
        )
        archive.writestr(
            "OEBPS/book.opf",
            (
                '<package xmlns="http://www.idpf.org/2007/opf">'
                "<metadata><dc:title xmlns:dc="
                '"http://purl.org/dc/elements/1.1/">The Book</dc:title>'
                "</metadata><manifest><item id=\"chapter\" "
                "href=\"chapter.xhtml\" media-type=\"application/xhtml+xml\"/>"
                "</manifest><spine><itemref idref=\"chapter\"/></spine>"
                "</package>"
            ),
        )
        archive.writestr(
            "OEBPS/chapter.xhtml",
            "<html><head><title>ignored</title></head><body>"
            "<h1>Arrival</h1><p>Mira reached the station.</p>"
            "<script>not story text</script></body></html>",
        )
    return output.getvalue()


class StoryIngestionTests(unittest.TestCase):
    def test_txt_preserves_text_and_returns_safe_source_metadata(self):
        source = extract_story(
            r"C:\private\story.txt",
            b"\xef\xbb\xbfA story.\r\nA second line.",
        )

        self.assertEqual(source.text, "A story.\nA second line.")
        self.assertEqual(source.filename, "story.txt")
        self.assertEqual(source.source_type, "text")
        self.assertEqual(len(source.sha256), 64)
        self.assertEqual(source.provenance[0]["source_position"], 0)

    def test_epub_reads_spine_order_and_ignores_non_story_markup(self):
        source = extract_story("story.epub", _epub_bytes())

        self.assertEqual(source.title, "The Book")
        self.assertIn("Arrival", source.text)
        self.assertIn("Mira reached the station.", source.text)
        self.assertNotIn("ignored", source.text)
        self.assertNotIn("not story text", source.text)
        self.assertEqual(source.provenance[0]["chapter_number"], 1)
        self.assertEqual(source.provenance[0]["chapter_title"], "Arrival")
        self.assertEqual(source.provenance[0]["paragraph_index"], 1)

    def test_unsupported_format_returns_stable_error(self):
        with self.assertRaises(StoryImportError) as raised:
            extract_story("story.cbr", b"Rar!\x1a\x07")

        self.assertEqual(raised.exception.code, "unsupported_story_format")

    def test_pdf_text_has_page_and_paragraph_source_positions(self):
        source = extract_story(
            "story.pdf",
            _pdf_with_text("First paragraph.\n\nSecond paragraph."),
        )

        self.assertIn("First paragraph.", source.text)
        self.assertEqual(source.provenance[0]["page_number"], 1)
        self.assertEqual(source.provenance[0]["paragraph_index"], 1)
        self.assertEqual(
            source.text[
                source.provenance[0]["text_start"]:
                source.provenance[0]["text_end"]
            ],
            "First paragraph.",
        )
        self.assertFalse(source.requires_ocr)

    def test_malformed_pdf_is_rejected(self):
        with self.assertRaises(StoryImportError) as raised:
            extract_story("story.pdf", b"%PDF-this is not a valid PDF")

        self.assertEqual(raised.exception.code, "invalid_pdf")

    def test_encrypted_pdf_is_rejected_without_password_guessing(self):
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.encrypt("secret")
        output = io.BytesIO()
        writer.write(output)

        with self.assertRaises(StoryImportError) as raised:
            extract_story("story.pdf", output.getvalue())

        self.assertEqual(raised.exception.code, "encrypted_pdf")

    def test_image_only_pdf_requires_ocr(self):
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        output = io.BytesIO()
        writer.write(output)

        source = extract_story("scan.pdf", output.getvalue())

        self.assertTrue(source.requires_ocr)
        self.assertEqual(source.warnings, ("ocr_required",))
        self.assertEqual(source.text, "")

    def test_cbz_pages_are_naturally_ordered_and_have_provenance(self):
        png = _png_pixel()
        source = extract_story(
            "comic.cbz",
            _cbz_bytes(
                [
                    ("10.png", png),
                    ("2.png", png),
                    ("1.png", png),
                ]
            ),
        )

        self.assertEqual(
            [page.archive_entry for page in source.pages],
            ["1.png", "2.png", "10.png"],
        )
        self.assertEqual(
            [item["page_number"] for item in source.provenance],
            [1, 2, 3],
        )
        self.assertTrue(source.requires_ocr)

    def test_cbz_rejects_invalid_image_payloads(self):
        with self.assertRaises(StoryImportError) as raised:
            extract_story("comic.cbz", _cbz_bytes([("1.png", b"not a PNG")]))

        self.assertEqual(raised.exception.code, "invalid_comic_image")

    def test_cbz_rejects_path_traversal(self):
        with self.assertRaises(StoryImportError) as raised:
            extract_story(
                "comic.cbz",
                _cbz_bytes([("../outside.png", _png_pixel())]),
            )

        self.assertEqual(raised.exception.code, "unsafe_comic_archive")

    def test_cbz_enforces_total_decompressed_size_limit(self):
        with patch(
            "projects.story_document_formats.MAX_ARCHIVE_UNCOMPRESSED_BYTES",
            10,
        ):
            with self.assertRaises(StoryImportError) as raised:
                extract_story(
                    "comic.cbz",
                    _cbz_bytes([("1.png", _png_pixel())]),
                )

        self.assertEqual(raised.exception.code, "archive_size_limit")

    def test_cbr_is_explicitly_unsupported(self):
        with self.assertRaises(StoryImportError) as raised:
            extract_story("comic.cbr", b"Rar!\x1a\x07")

        self.assertEqual(raised.exception.code, "unsupported_story_format")

    def test_corrupt_epub_is_rejected(self):
        with self.assertRaises(StoryImportError) as raised:
            extract_story("story.epub", b"not a zip archive")

        self.assertEqual(raised.exception.code, "invalid_story_file")

    def test_oversized_upload_is_rejected_before_parsing(self):
        with patch("projects.story_ingestion.MAX_UPLOAD_BYTES", 3):
            with self.assertRaises(StoryImportError) as raised:
                extract_story("story.txt", b"four")

        self.assertEqual(raised.exception.code, "story_file_too_large")

    def test_empty_text_is_rejected(self):
        with self.assertRaises(StoryImportError) as raised:
            extract_story("story.txt", b" \n\t")

        self.assertEqual(raised.exception.code, "story_text_unavailable")

    def test_source_reference_does_not_retain_uploaded_directories(self):
        source = extract_story("../../private/story.txt", b"A story.")

        self.assertEqual(source.filename, "story.txt")
        self.assertNotIn("private", source.filename)


if __name__ == "__main__":
    unittest.main()
