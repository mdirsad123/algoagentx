"""Safe text extraction for knowledge-base uploads (PDF, DOCX, TXT/Markdown).

Security rules:
* Type is decided by extension AND file signature; anything else is rejected.
* Size is capped (KNOWLEDGE_UPLOAD_MAX_BYTES) and every decompression is bounded (zip bombs,
  Flate bombs). Archive members are never written to disk.
* Nothing in a document is ever executed or followed: no macros, scripts, links, embedded files
  or external entities. PDFs containing JavaScript, launch actions or embedded files, encrypted
  PDFs and macro-enabled Word files are rejected. XML with DOCTYPE/ENTITY declarations is
  rejected before parsing.
* Output is plain text (control characters stripped, length capped). Uploaded text only ever
  becomes a DRAFT article that an authorised admin must review before publishing.
"""
from __future__ import annotations

import hashlib
import io
import re
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Any, Optional
from xml.etree import ElementTree

MAX_TEXT_CHARS = 200_000
MAX_DECOMPRESSED_BYTES = 40 * 1024 * 1024
MAX_ZIP_MEMBERS = 2000
MAX_PDF_STREAMS = 5000
MIN_TEXT_CHARS = 20

ALLOWED_EXTENSIONS = {".pdf": "pdf", ".docx": "docx", ".txt": "txt", ".md": "txt"}


class ExtractionError(ValueError):
    """Upload rejected. ``code`` is stable for clients; the message is safe to show."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class ExtractedDocument:
    text: str
    title: str
    kind: str
    meta: dict[str, Any] = field(default_factory=dict)


_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f​-‏‪-‮⁦-⁩]")


def _normalise(text: str) -> str:
    text = unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = _CONTROL_RE.sub("", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()[:MAX_TEXT_CHARS]


def _title_from(filename: str, text: str) -> str:
    for line in text.splitlines():
        candidate = line.strip().lstrip("#").strip()
        if 3 <= len(candidate) <= 150:
            return candidate
    stem = re.sub(r"\.[A-Za-z0-9]+$", "", filename or "").replace("_", " ").replace("-", " ").strip()
    return (stem or "Uploaded document")[:150]


def extract_document(filename: str, data: bytes, *, max_bytes: int) -> ExtractedDocument:
    name = (filename or "").strip()
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    kind = ALLOWED_EXTENSIONS.get(ext)
    if kind is None:
        raise ExtractionError("KB_UPLOAD_TYPE", "Only PDF, DOCX and TXT/Markdown files can be uploaded.")
    if not data:
        raise ExtractionError("KB_UPLOAD_EMPTY", "The file is empty.")
    if len(data) > max_bytes:
        raise ExtractionError("KB_UPLOAD_TOO_LARGE", f"The file is larger than {max_bytes // (1024 * 1024) or 1} MB.")
    if kind == "pdf":
        text, meta = _extract_pdf(data)
    elif kind == "docx":
        text, meta = _extract_docx(data)
    else:
        text, meta = _extract_txt(data)
    text = _normalise(text)
    if len(re.sub(r"\s", "", text)) < MIN_TEXT_CHARS:
        raise ExtractionError("KB_UPLOAD_NO_TEXT", "No readable text was found in this file (scanned images and empty documents are not supported).")
    meta.update(
        {
            "filename": re.sub(r"[^\w.\- ]", "_", name)[:200],
            "type": kind,
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "extracted_chars": len(text),
            "truncated": len(text) >= MAX_TEXT_CHARS,
        }
    )
    return ExtractedDocument(text=text, title=_title_from(name, text), kind=kind, meta=meta)


# ------------------------------------------------------------------ TXT / Markdown

def _extract_txt(data: bytes) -> tuple[str, dict[str, Any]]:
    if b"\x00" in data:
        raise ExtractionError("KB_UPLOAD_MALFORMED", "This does not look like a text file.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ExtractionError("KB_UPLOAD_MALFORMED", "Text files must be UTF-8 encoded.") from None
    return text, {}


# ------------------------------------------------------------------ DOCX

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_FORBIDDEN_DOCX_PARTS = ("vbaproject.bin", "vbadata.xml")


def _safe_xml(raw: bytes) -> ElementTree.Element:
    head = raw[:4096].lower()
    if b"<!doctype" in head or b"<!entity" in raw.lower():
        raise ExtractionError("KB_UPLOAD_MALFORMED", "The document contains XML declarations that are not allowed.")
    try:
        return ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        raise ExtractionError("KB_UPLOAD_MALFORMED", "The Word document is damaged or not a valid DOCX file.") from None


def _extract_docx(data: bytes) -> tuple[str, dict[str, Any]]:
    if not data.startswith(b"PK\x03\x04"):
        raise ExtractionError("KB_UPLOAD_MALFORMED", "This is not a valid DOCX file.")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        infos = archive.infolist()
    except (zipfile.BadZipFile, ValueError):
        raise ExtractionError("KB_UPLOAD_MALFORMED", "The Word document is damaged or not a valid DOCX file.") from None
    if len(infos) > MAX_ZIP_MEMBERS:
        raise ExtractionError("KB_UPLOAD_MALFORMED", "The Word document has too many parts.")
    names = {i.filename.lower(): i for i in infos}
    if any(i.flag_bits & 0x1 for i in infos):
        raise ExtractionError("KB_UPLOAD_MALFORMED", "Encrypted documents are not supported.")
    if any(n.endswith(_FORBIDDEN_DOCX_PARTS) for n in names):
        raise ExtractionError("KB_UPLOAD_ACTIVE_CONTENT", "Macro-enabled documents are not accepted.")
    if "[content_types].xml" not in names or "word/document.xml" not in names:
        raise ExtractionError("KB_UPLOAD_MALFORMED", "This is not a valid DOCX file.")
    if sum(i.file_size for i in infos) > MAX_DECOMPRESSED_BYTES:
        raise ExtractionError("KB_UPLOAD_MALFORMED", "The Word document expands to an unsafe size.")
    content_types = _read_member(archive, names["[content_types].xml"])
    if b"macroenabled" in content_types.lower():
        raise ExtractionError("KB_UPLOAD_ACTIVE_CONTENT", "Macro-enabled documents are not accepted.")
    root = _safe_xml(_read_member(archive, names["word/document.xml"]))
    lines: list[str] = []
    for para in root.iter(f"{_W}p"):
        style = para.find(f"{_W}pPr/{_W}pStyle")
        style_name = (style.get(f"{_W}val") if style is not None else "") or ""
        parts: list[str] = []
        for node in para.iter():
            if node.tag == f"{_W}t" and node.text:
                parts.append(node.text)
            elif node.tag == f"{_W}tab":
                parts.append("\t")
            elif node.tag in (f"{_W}br", f"{_W}cr"):
                parts.append("\n")
        line = "".join(parts).strip()
        if not line:
            lines.append("")
            continue
        match = re.match(r"(?i)heading\s*([1-6])", style_name)
        if match:
            level = min(int(match.group(1)) + 1, 4)  # Heading 1 -> "##" so chunking keeps sections
            line = "#" * level + " " + line
        elif style_name.lower().startswith("listparagraph"):
            line = "- " + line
        lines.append(line)
    return "\n".join(lines), {"paragraphs": sum(1 for line in lines if line)}


def _read_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    if info.file_size > MAX_DECOMPRESSED_BYTES:
        raise ExtractionError("KB_UPLOAD_MALFORMED", "The Word document expands to an unsafe size.")
    with archive.open(info) as handle:
        raw = handle.read(MAX_DECOMPRESSED_BYTES + 1)
    if len(raw) > MAX_DECOMPRESSED_BYTES:
        raise ExtractionError("KB_UPLOAD_MALFORMED", "The Word document expands to an unsafe size.")
    return raw


# ------------------------------------------------------------------ PDF

_ACTIVE_PDF_RE = re.compile(rb"/(JavaScript|JS|Launch|EmbeddedFile|RichMedia|XFA|SubmitForm|ImportData)\b")
_STREAM_RE = re.compile(rb"stream\r?\n")


def _extract_pdf(data: bytes) -> tuple[str, dict[str, Any]]:
    if not data.lstrip()[:5].startswith(b"%PDF-"):
        raise ExtractionError("KB_UPLOAD_MALFORMED", "This is not a valid PDF file.")
    if b"%%EOF" not in data[-2048:]:
        raise ExtractionError("KB_UPLOAD_MALFORMED", "The PDF is incomplete or damaged.")
    if re.search(rb"/Encrypt\b", data):
        raise ExtractionError("KB_UPLOAD_MALFORMED", "Encrypted PDFs are not supported.")
    if _ACTIVE_PDF_RE.search(data):
        raise ExtractionError("KB_UPLOAD_ACTIVE_CONTENT", "PDFs with scripts, actions, forms or embedded files are not accepted.")
    text = _extract_pdf_pypdf(data)
    engine = "pypdf"
    if text is None:
        text = _extract_pdf_builtin(data)
        engine = "builtin"
    pages = len(re.findall(rb"/Type\s*/Page\b", data))
    return text, {"pages": pages, "pdf_engine": engine}


def _extract_pdf_pypdf(data: bytes) -> Optional[str]:
    try:  # optional dependency; used when installed
        from pypdf import PdfReader  # type: ignore
    except Exception:
        return None
    try:
        reader = PdfReader(io.BytesIO(data))
        return "\n\n".join((page.extract_text() or "") for page in reader.pages[:500])
    except Exception:
        raise ExtractionError("KB_UPLOAD_MALFORMED", "The PDF is damaged or not supported.") from None


def _inflate(raw: bytes, budget: int) -> bytes:
    decompressor = zlib.decompressobj()
    try:
        out = decompressor.decompress(raw, budget + 1)
    except zlib.error:
        return b""
    if len(out) > budget:
        raise ExtractionError("KB_UPLOAD_MALFORMED", "The PDF expands to an unsafe size.")
    return out


def _extract_pdf_builtin(data: bytes) -> str:
    """Bounded text extraction from content streams (Tj/TJ/'/" operators, Flate or uncompressed).

    Good for text PDFs exported from editors; scanned PDFs and exotic font encodings produce no
    readable text and are rejected by the caller.
    """
    texts: list[str] = []
    budget = MAX_DECOMPRESSED_BYTES
    count = 0
    pos = 0
    while True:
        match = _STREAM_RE.search(data, pos)
        if not match:
            break
        count += 1
        if count > MAX_PDF_STREAMS:
            raise ExtractionError("KB_UPLOAD_MALFORMED", "The PDF has too many content streams.")
        start = match.end()
        end = data.find(b"endstream", start)
        if end < 0:
            break
        header = data[max(0, match.start() - 400):match.start()]
        dict_start = header.rfind(b"<<")
        header = header[dict_start:] if dict_start >= 0 else header
        raw = data[start:end]
        pos = end + 9
        if re.search(rb"/Subtype\s*/(Image|XML)|/Type\s*/(XObject|Metadata|ObjStm|XRef)", header):
            continue
        filters = re.findall(rb"/(FlateDecode|DCTDecode|LZWDecode|ASCII85Decode|ASCIIHexDecode|JBIG2Decode|CCITTFaxDecode|JPXDecode|RunLengthDecode)", header)
        if filters and filters != [b"FlateDecode"]:
            continue
        content = _inflate(raw, budget) if filters else raw
        budget -= len(content)
        if budget <= 0:
            raise ExtractionError("KB_UPLOAD_MALFORMED", "The PDF expands to an unsafe size.")
        if b"BT" not in content:
            continue
        texts.append(_content_text(content))
    return "\n\n".join(t for t in texts if t.strip())


_TOKEN_RE = re.compile(rb"\((?:\\.|[^\\)])*\)|<[0-9A-Fa-f\s]*>|\[|\]|T\*|Tj|TJ|Td|TD|Tm|ET|BT|'|\"")
_ESCAPES = {b"n": "\n", b"r": "", b"t": "\t", b"b": "", b"f": "", b"(": "(", b")": ")", b"\\": "\\"}


def _decode_literal(raw: bytes) -> str:
    out: list[str] = []
    i = 0
    body = raw[1:-1]
    while i < len(body):
        ch = body[i:i + 1]
        if ch == b"\\" and i + 1 < len(body):
            nxt = body[i + 1:i + 2]
            if nxt in _ESCAPES:
                out.append(_ESCAPES[nxt])
                i += 2
                continue
            octal = re.match(rb"[0-7]{1,3}", body[i + 1:i + 4])
            if octal:
                out.append(chr(int(octal.group(0), 8) & 0xFF))
                i += 1 + len(octal.group(0))
                continue
            i += 1
            continue
        out.append(chr(body[i]))
        i += 1
    return "".join(out)


def _decode_hex(raw: bytes) -> str:
    digits = re.sub(rb"\s", b"", raw[1:-1])
    if len(digits) % 2:
        digits += b"0"
    try:
        value = bytes.fromhex(digits.decode("ascii"))
    except ValueError:
        return ""
    if len(value) >= 2 and value[0] == 0 and all(b == 0 for b in value[0::2]):
        value = value[1::2]  # simple 2-byte encodings with an ASCII low byte
    text = value.decode("latin-1")
    printable = sum(1 for c in text if c.isprintable() or c.isspace())
    return text if text and printable / len(text) > 0.9 else ""


def _content_text(content: bytes) -> str:
    lines: list[str] = []
    current: list[str] = []
    in_text = False
    for token in _TOKEN_RE.findall(content):
        if token == b"BT":
            in_text = True
            continue
        if token == b"ET":
            in_text = False
            if current:
                lines.append("".join(current))
                current = []
            continue
        if not in_text:
            continue
        if token.startswith(b"("):
            current.append(_decode_literal(token))
        elif token.startswith(b"<"):
            current.append(_decode_hex(token))
        elif token in (b"T*", b"Td", b"TD", b"Tm", b"'", b'"'):
            if current and token != b"Tm":
                lines.append("".join(current))
                current = []
            elif current:
                current.append(" ")
    if current:
        lines.append("".join(current))
    return "\n".join(line.strip() for line in lines if line.strip())
