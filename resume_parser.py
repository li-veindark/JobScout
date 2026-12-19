"""
resume_parser.py - turn an uploaded resume file (PDF or DOCX) into plain text.

Only the text is stored (profiles.resume_text), not the file: it's all the
matcher needs, and it keeps less personal data around.
"""

import io
import re

from docx import Document
from pypdf import PdfReader

ALLOWED_EXTENSIONS = {".pdf", ".docx"}
MAX_FILE_BYTES = 5 * 1024 * 1024   # 5 MB is plenty for a resume
MIN_TEXT_CHARS = 200               # less than this = probably a scanned image
MAX_TEXT_CHARS = 20_000            # ~6-7 pages; keeps Gemini prompts small


class ResumeError(ValueError):
    """A problem the user can fix (wrong type, too big, no text)."""


def extract_text(filename, data):
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise ResumeError("Please upload a PDF or DOCX file.")
    if len(data) > MAX_FILE_BYTES:
        raise ResumeError("File is larger than 5 MB.")

    try:
        if ext == ".pdf":
            pages = PdfReader(io.BytesIO(data)).pages
            text = "\n".join(page.extract_text() or "" for page in pages)
        else:
            doc = Document(io.BytesIO(data))
            parts = [p.text for p in doc.paragraphs]
            # Many resume templates put content in tables; read those too.
            for table in doc.tables:
                for row in table.rows:
                    parts.append(" | ".join(cell.text for cell in row.cells))
            text = "\n".join(parts)
    except Exception:
        raise ResumeError("Couldn't read that file. Is it a valid PDF or DOCX?")

    # Tidy whitespace left by PDF layout: trailing spaces, runs of blank lines.
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()

    if len(text) < MIN_TEXT_CHARS:
        raise ResumeError("Found almost no text in that file. If it's a scanned "
                          "image, export a text-based PDF instead (e.g. from Overleaf or Word).")
    return text[:MAX_TEXT_CHARS]
