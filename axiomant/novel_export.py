"""Deterministic manuscript and backup exports for Story Engineering."""
from __future__ import annotations

import json
from datetime import datetime, timezone
import re
import zipfile
from io import BytesIO
from xml.sax.saxutils import escape

from .apps import AppError, AppService


def _chunks(text: str) -> list[str]:
    """Keep paragraph boundaries and never emit empty manuscript blocks."""
    return [p.strip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]


def export_markdown(service: AppService, project: str, novel_id: str) -> str:
    data = service.manuscript(project, novel_id)
    novel = data["novel"]
    front = [f"# {novel['title']}", ""]
    if novel["data"].get("author"):
        front.append(f"**Autor:** {novel['data']['author']}  ")
    if novel["data"].get("synopsis"):
        front.extend(["", "## Synopsis", "", novel["data"]["synopsis"]])
    # The assembled manuscript starts with chapter headings.  Avoid a second
    # duplicate novel heading in the body while retaining a useful title page.
    body = data["text"]
    return "\n".join(front).rstrip() + "\n\n" + body


def _docx_xml(text: str) -> str:
    paragraphs = []
    for block in _chunks(text):
        lines = block.splitlines()
        if lines and re.fullmatch(r"#{1,6}\s+.+", lines[0]):
            level = len(lines[0]) - len(lines[0].lstrip("#"))
            heading = lines[0].lstrip("#").strip()
            style = "Title" if level == 1 else "Heading1" if level == 2 else "Heading2"
            paragraphs.append(f'<w:p><w:pPr><w:pStyle w:val="{style}"/></w:pPr><w:r><w:t xml:space="preserve">{escape(heading)}</w:t></w:r></w:p>')
            lines = lines[1:]
        for line in lines:
            if line.strip():
                paragraphs.append(f'<w:p><w:r><w:t xml:space="preserve">{escape(line)}</w:t></w:r></w:p>')
        paragraphs.append("<w:p/>")
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f'<w:body>{"".join(paragraphs)}<w:sectPr/></w:body></w:document>')


def export_docx(service: AppService, project: str, novel_id: str) -> bytes:
    """Create a real Office Open XML document using only the standard library."""
    text = export_markdown(service, project, novel_id)
    novel = service.get_novel(project, novel_id)
    if novel is None:
        raise AppError("Novel not found.")
    content_types = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
</Types>'''
    rels = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>'''
    document_rels = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>'''
    styles = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
<w:style w:type="paragraph" w:styleId="Normal"><w:name w:val="Normal"/><w:rPr><w:rFonts w:ascii="Georgia" w:hAnsi="Georgia"/><w:sz w:val="24"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/><w:basedOn w:val="Normal"/><w:rPr><w:b/><w:sz w:val="36"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:rPr><w:b/><w:sz w:val="30"/></w:rPr></w:style>
<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/><w:basedOn w:val="Normal"/><w:rPr><w:b/><w:sz w:val="26"/></w:rPr></w:style>
</w:styles>'''
    output = BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", rels)
        archive.writestr("word/document.xml", _docx_xml(text))
        archive.writestr("word/styles.xml", styles)
        archive.writestr("word/_rels/document.xml.rels", document_rels)
    return output.getvalue()


def export_epub(service: AppService, project: str, novel_id: str) -> bytes:
    """Create an EPUB 3 with escaped XHTML and stable reading order."""
    data = service.manuscript(project, novel_id)
    novel = data["novel"]
    if novel is None:
        raise AppError("Novel not found.")
    title = novel["title"]
    body_parts = [f"<h1>{escape(title)}</h1>"]
    if novel["data"].get("synopsis"):
        body_parts.append(f"<h2>Synopsis</h2><p>{escape(novel['data']['synopsis'])}</p>")
    for chapter in sorted(data["chapters"], key=lambda c: (c["data"].get("order", 0), c["title"])):
        body_parts.append(f"<h2>Kapitel {chapter['data'].get('order', 0)}: {escape(chapter['title'])}</h2>")
        scenes = [s for s in data["scenes"] if s.get("chapter_id") == chapter["id"]]
        for scene in sorted(scenes, key=lambda s: (s["data"].get("order", 0), s["data"].get("name", ""))):
            text = scene["data"].get("text", "").strip()
            if not text:
                continue
            body_parts.append(f"<h3>{escape(scene['data']['name'])}</h3>")
            body_parts.extend(f"<p>{escape(p)}</p>" for p in _chunks(text))
    xhtml = ('<?xml version="1.0" encoding="utf-8"?>'
             '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>' + escape(title) +
             '</title></head><body>' + "".join(body_parts) + '</body></html>')
    container = '''<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>'''
    opf = f'''<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">urn:uuid:{novel['id']}</dc:identifier>
<dc:title>{escape(title)}</dc:title><dc:language>de</dc:language><meta property="dcterms:modified">{datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")}</meta></metadata>
<manifest><item id="book" href="book.xhtml" media-type="application/xhtml+xml"/></manifest>
<spine><itemref idref="book"/></spine></package>'''
    output = BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("OEBPS/content.opf", opf)
        archive.writestr("OEBPS/book.xhtml", xhtml)
    return output.getvalue()


def export_pdf(service: AppService, project: str, novel_id: str) -> bytes:
    """Create a paginated PDF using built-in Times fonts and WinAnsi text."""
    text = export_markdown(service, project, novel_id)
    try:
        text.encode("cp1252")
    except UnicodeEncodeError as exc:
        raise AppError("PDF export currently supports Latin/Western European characters. Use Markdown, DOCX or EPUB for other scripts.") from exc
    lines = []
    for raw in text.splitlines() or [""]:
        while len(raw) > 88:
            lines.append(raw[:88])
            raw = raw[88:]
        lines.append(raw)
    pages = [lines[i:i + 48] for i in range(0, len(lines), 48)] or [[""]]
    # Object numbers are fixed before writing so page parent references are valid.
    font_id, pages_id, catalog_id = 1, 2, 3
    first_page_id = 4
    page_count = len(pages)
    objects: dict[int, bytes] = {
        font_id: b"<< /Type /Font /Subtype /Type1 /BaseFont /Times-Roman /Encoding /WinAnsiEncoding >>",
        pages_id: b"",  # filled after page ids are known
        catalog_id: f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode(),
    }
    for index, page in enumerate(pages):
        page_id = first_page_id + index * 2
        content_id = page_id + 1
        stream = bytearray(b"BT /F1 11 Tf 50 790 Td 15 TL\n")
        for line in page:
            safe = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            stream.extend(b"(" + safe.encode("cp1252") + b") Tj T*\n")
        stream.extend(b"ET")
        objects[content_id] = b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + bytes(stream) + b"\nendstream"
        objects[page_id] = (f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 595 842] "
                            f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {content_id} 0 R >>").encode()
    kids = " ".join(f"{first_page_id + i * 2} 0 R" for i in range(page_count))
    objects[pages_id] = f"<< /Type /Pages /Kids [{kids}] /Count {page_count} >>".encode()
    output = bytearray(b"%PDF-1.4\n")
    offsets = {0: 0}
    for number in sorted(objects):
        offsets[number] = len(output)
        output.extend(f"{number} 0 obj\n".encode() + objects[number] + b"\nendobj\n")
    xref = len(output)
    size = max(objects) + 1
    output.extend(f"xref\n0 {size}\n".encode())
    output.extend(b"0000000000 65535 f \n")
    for number in range(1, size):
        output.extend(f"{offsets.get(number, 0):010d} 00000 n \n".encode())
    output.extend(f"trailer\n<< /Size {size} /Root {catalog_id} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(output)


EXPORTERS = {"markdown": export_markdown, "docx": export_docx, "epub": export_epub, "pdf": export_pdf}
MIME = {"markdown": "text/markdown; charset=utf-8", "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "epub": "application/epub+zip", "pdf": "application/pdf"}
EXT = {"markdown": ".md", "docx": ".docx", "epub": ".epub", "pdf": ".pdf"}


def export_novel(service: AppService, project: str, novel_id: str, kind: str):
    if kind not in EXPORTERS:
        raise AppError("Choose markdown, docx, epub or pdf export.")
    result = EXPORTERS[kind](service, project, novel_id)
    return result, MIME[kind], EXT[kind]
