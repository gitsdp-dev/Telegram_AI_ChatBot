"""Media & document ingestion: 20 MB limit guard, File API upload, safe ZIP/Office/PDF extraction."""

from __future__ import annotations

import asyncio
import io
import logging
import os
import posixpath
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aiogram import Bot
from aiogram.types import Message
from google.genai import types

from bot.config import AppConfig
from bot.gemini_client import GeminiClient

logger = logging.getLogger(__name__)


class FileTooLargeError(ValueError):
    """Raised when a Telegram file exceeds the 20 MB Bot API download limit."""


class UnsafeArchiveError(ValueError):
    """Raised when a ZIP archive fails zip-slip or zip-bomb safety checks."""


@dataclass
class ExtractedMedia:
    media_kind: str
    file_id: str
    file_name: str | None = None
    mime_type: str | None = None
    file_size: int | None = None


@dataclass
class PreparedMediaPayload:
    parts: list[Any] = field(default_factory=list)
    extracted_text: str = ""
    uploaded_files: list[Any] = field(default_factory=list)
    temp_paths: list[Path] = field(default_factory=list)
    description: str = ""


_TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".yaml", ".yml", ".xml",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".html", ".htm", ".css", ".scss",
    ".java", ".c", ".cpp", ".cc", ".h", ".hpp", ".go", ".rs", ".rb", ".php",
    ".sh", ".bash", ".ps1", ".sql", ".ini", ".toml", ".cfg", ".conf", ".log",
    ".env.example", ".dockerfile",
}


def inspect_message_media(message: Message) -> ExtractedMedia | None:
    """Extract normalized media metadata from any supported Telegram attachment."""
    if message.photo:
        largest = message.photo[-1]
        return ExtractedMedia(
            media_kind="photo",
            file_id=largest.file_id,
            file_name="image.jpg",
            mime_type="image/jpeg",
            file_size=largest.file_size,
        )
    if message.voice:
        return ExtractedMedia(
            media_kind="voice",
            file_id=message.voice.file_id,
            file_name="voice.ogg",
            mime_type=message.voice.mime_type or "audio/ogg",
            file_size=message.voice.file_size,
        )
    if message.audio:
        return ExtractedMedia(
            media_kind="audio",
            file_id=message.audio.file_id,
            file_name=message.audio.file_name or "audio.mp3",
            mime_type=message.audio.mime_type or "audio/mpeg",
            file_size=message.audio.file_size,
        )
    if message.video:
        return ExtractedMedia(
            media_kind="video",
            file_id=message.video.file_id,
            file_name=message.video.file_name or "video.mp4",
            mime_type=message.video.mime_type or "video/mp4",
            file_size=message.video.file_size,
        )
    if message.video_note:
        return ExtractedMedia(
            media_kind="video_note",
            file_id=message.video_note.file_id,
            file_name="video_note.mp4",
            mime_type="video/mp4",
            file_size=message.video_note.file_size,
        )
    if message.animation:
        return ExtractedMedia(
            media_kind="animation",
            file_id=message.animation.file_id,
            file_name=message.animation.file_name or "animation.mp4",
            mime_type=message.animation.mime_type or "video/mp4",
            file_size=message.animation.file_size,
        )
    if message.document:
        doc = message.document
        mime = doc.mime_type or "application/octet-stream"
        name = doc.file_name or "document"
        kind = "image" if mime.startswith("image/") else "document"
        return ExtractedMedia(
            media_kind=kind,
            file_id=doc.file_id,
            file_name=name,
            mime_type=mime,
            file_size=doc.file_size,
        )
    return None


def safe_extract_zip_text(
    zip_bytes: bytes,
    *,
    max_files: int = 25,
    max_uncompressed_bytes: int = 10 * 1024 * 1024,
    max_output_chars: int = 40000,
) -> str:
    """Safely inspect a ZIP archive in memory with zip-slip & zip-bomb guards."""
    sections: list[str] = []
    skipped: list[str] = []
    total_read = 0
    processed_files = 0

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        infos = zf.infolist()
        if len(infos) > max_files * 4:
            raise UnsafeArchiveError(f"ZIP contains too many entries ({len(infos)}).")

        for info in infos:
            if info.is_dir():
                continue
            raw_name = info.filename.replace("\\", "/")
            norm_name = posixpath.normpath(raw_name)
            if (
                raw_name.startswith("/")
                or norm_name.startswith("..")
                or "/../" in f"/{norm_name}/"
                or (len(raw_name) >= 2 and raw_name[1] == ":")
            ):
                raise UnsafeArchiveError(f"Unsafe path detected inside ZIP: {info.filename}")

            if info.file_size > max_uncompressed_bytes:
                skipped.append(f"{norm_name} (too large: {info.file_size} bytes)")
                continue

            if processed_files >= max_files:
                skipped.append(f"{norm_name} (file limit reached)")
                continue

            ext = Path(norm_name).suffix.lower()
            if ext not in _TEXT_EXTENSIONS and Path(norm_name).name.lower() not in {"dockerfile", "makefile", "readme"}:
                skipped.append(f"{norm_name} (binary/unsupported)")
                continue

            # Stream-read with hard byte cap so spoofed headers cannot cause OOM
            buf = bytearray()
            with zf.open(info, "r") as member:
                while True:
                    chunk = member.read(65536)
                    if not chunk:
                        break
                    total_read += len(chunk)
                    if total_read > max_uncompressed_bytes:
                        raise UnsafeArchiveError("ZIP uncompressed size exceeds safety limit.")
                    buf.extend(chunk)

            processed_files += 1
            text = bytes(buf).decode("utf-8", errors="replace").strip()
            sections.append(f"--- FILE: {norm_name} ---\n{text}")

    output = "\n\n".join(sections)
    if skipped:
        output += "\n\n--- SKIPPED ENTRIES ---\n" + "\n".join(skipped[:30])
    if len(output) > max_output_chars:
        output = output[:max_output_chars] + "\n\n...[truncated due to length]..."
    return output or "(ZIP archive contained no readable text files.)"


def _extract_docx_text(data: bytes, max_chars: int) -> str:
    from docx import Document as DocxDocument

    doc = DocxDocument(io.BytesIO(data))
    parts: list[str] = [p.text for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip().replace("\n", " ") for c in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    text = "\n".join(parts)
    return text[:max_chars] + ("\n...[truncated]..." if len(text) > max_chars else "")


def _extract_xlsx_text(data: bytes, max_chars: int) -> str:
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    out: list[str] = []
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            out.append(f"=== Sheet: {sheet_name} ===")
            row_count = 0
            for row in ws.iter_rows(values_only=True):
                row_count += 1
                if row_count > 500:
                    out.append("...(remaining rows truncated)...")
                    break
                vals = ["" if v is None else str(v) for v in row]
                if any(vals):
                    out.append("\t".join(vals))
    finally:
        wb.close()
    text = "\n".join(out)
    return text[:max_chars] + ("\n...[truncated]..." if len(text) > max_chars else "")


def _extract_pdf_text(data: bytes, max_chars: int) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    pages: list[str] = []
    for idx, page in enumerate(reader.pages, start=1):
        txt = (page.extract_text() or "").strip()
        if txt:
            pages.append(f"--- Page {idx} ---\n{txt}")
        if sum(len(p) for p in pages) >= max_chars:
            break
    text = "\n\n".join(pages)
    return text[:max_chars] + ("\n...[truncated]..." if len(text) > max_chars else "")


async def download_and_prepare_media(
    *,
    bot: Bot,
    gemini: GeminiClient,
    config: AppConfig,
    media: ExtractedMedia,
) -> PreparedMediaPayload:
    """Enforce 20 MB Telegram limit, download file, and convert to Gemini-ready parts/text."""
    max_bytes = config.media.telegram_max_download_bytes
    if media.file_size is not None and media.file_size > max_bytes:
        mb = media.file_size / (1024 * 1024)
        raise FileTooLargeError(
            f"This file is {mb:.1f} MB, which exceeds Telegram's 20 MB bot download limit. "
            "Please send a smaller file or split/compress it first."
        )

    tg_file = await bot.get_file(media.file_id)
    if tg_file.file_size is not None and tg_file.file_size > max_bytes:
        mb = tg_file.file_size / (1024 * 1024)
        raise FileTooLargeError(
            f"This file is {mb:.1f} MB, which exceeds Telegram's 20 MB bot download limit. "
            "Please send a smaller file or split/compress it first."
        )

    buf = io.BytesIO()
    await bot.download_file(tg_file.file_path, destination=buf)
    data = buf.getvalue()
    if len(data) > max_bytes:
        raise FileTooLargeError(
            "This file exceeds Telegram's 20 MB bot download limit. Please send a smaller file."
        )

    payload = PreparedMediaPayload(description=media.file_name or media.media_kind)
    ext = Path(media.file_name or "").suffix.lower()
    mime = (media.mime_type or "application/octet-stream").lower()

    # 1. Images
    if media.media_kind in {"photo", "image"} or mime.startswith("image/"):
        img_mime = mime if mime.startswith("image/") else "image/jpeg"
        if img_mime == "image/webp" or img_mime == "image/gif":
            pass
        payload.parts.append(types.Part.from_bytes(data=data, mime_type=img_mime))
        return payload

    # 2. Audio / Voice / Video / Video Note / GIF Animation
    if media.media_kind in {"audio", "voice", "video", "video_note", "animation"}:
        if len(data) <= config.media.inline_max_bytes:
            payload.parts.append(types.Part.from_bytes(data=data, mime_type=mime))
            return payload

        # Larger audio/video -> upload via Gemini File API
        suffix = ext or (".ogg" if "audio" in mime else ".mp4")
        fd, tmp_str = tempfile.mkstemp(prefix="cc_media_", suffix=suffix)
        os.close(fd)
        tmp_path = Path(tmp_str)
        tmp_path.write_bytes(data)
        payload.temp_paths.append(tmp_path)
        uploaded = await gemini.upload_file_and_wait(tmp_path, mime_type=mime)
        payload.uploaded_files.append(uploaded)
        payload.parts.append(uploaded)
        return payload

    # 3. Documents
    max_chars = config.media.max_extracted_text_chars

    if ext == ".pdf" or mime == "application/pdf":
        if len(data) <= config.media.inline_max_bytes:
            payload.parts.append(types.Part.from_bytes(data=data, mime_type="application/pdf"))
        else:
            fd, tmp_str = tempfile.mkstemp(prefix="cc_pdf_", suffix=".pdf")
            os.close(fd)
            tmp_path = Path(tmp_str)
            tmp_path.write_bytes(data)
            payload.temp_paths.append(tmp_path)
            uploaded = await gemini.upload_file_and_wait(tmp_path, mime_type="application/pdf")
            payload.uploaded_files.append(uploaded)
            payload.parts.append(uploaded)
        # Also keep extracted text available as fallback if needed
        try:
            payload.extracted_text = await asyncio.to_thread(_extract_pdf_text, data, max_chars)
        except Exception:
            pass
        return payload

    if ext == ".docx":
        extracted = await asyncio.to_thread(_extract_docx_text, data, max_chars)
        payload.extracted_text = f"[Document: {media.file_name}]\n{extracted}"
        return payload

    if ext in {".xlsx", ".xlsm"}:
        extracted = await asyncio.to_thread(_extract_xlsx_text, data, max_chars)
        payload.extracted_text = f"[Spreadsheet: {media.file_name}]\n{extracted}"
        return payload

    if ext == ".zip" or mime == "application/zip":
        extracted = await asyncio.to_thread(
            safe_extract_zip_text,
            data,
            max_files=config.media.max_zip_files,
            max_uncompressed_bytes=config.media.max_zip_uncompressed_bytes,
            max_output_chars=max_chars,
        )
        payload.extracted_text = f"[ZIP Archive: {media.file_name}]\n{extracted}"
        return payload

    # Generic text / CSV / code files
    if mime.startswith("text/") or ext in _TEXT_EXTENSIONS or b"\x00" not in data[:2048]:
        decoded = data.decode("utf-8", errors="replace")
        if len(decoded) > max_chars:
            decoded = decoded[:max_chars] + "\n...[truncated]..."
        payload.extracted_text = f"[File: {media.file_name}]\n{decoded}"
        return payload

    raise ValueError(
        f"Unsupported binary document type ({media.file_name or mime}). "
        "Supported: images, audio/voice, video/GIF, PDF, DOCX, XLSX, ZIP, CSV, and text/code files."
    )


async def cleanup_media_payload(gemini: GeminiClient, payload: PreparedMediaPayload) -> None:
    """Delete any temporary local files and uploaded Gemini File API objects."""
    for f_obj in payload.uploaded_files:
        await gemini.delete_uploaded_file(f_obj)
    for path in payload.temp_paths:
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass
