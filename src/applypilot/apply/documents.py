"""Editable Word versions of the resume and cover letter for one application.

Each job gets a folder in ~/.applypilot/documents/. The person edits the .docx files
there, and the files uploaded to the job site are always copies of what is saved there.
"""

import hashlib
import logging
import os
import platform
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Inches, Pt, RGBColor

from applypilot import config, learning
from applypilot.scoring.sections import canonical, split_sections

logger = logging.getLogger(__name__)

RESUME = "Resume"
COVER_LETTER = "Cover_Letter"


def _slug(text: str, limit: int = 50) -> str:
    return re.sub(r"[^\w-]+", "_", text).strip("_")[:limit] or "document"


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _new_document() -> Document:
    doc = Document()
    for section in doc.sections:
        section.top_margin = section.bottom_margin = Inches(0.7)
        section.left_margin = section.right_margin = Inches(0.8)
    style = doc.styles["Normal"]
    style.font.name = "Calibri"
    style.font.size = Pt(11)
    style.paragraph_format.space_after = Pt(3)
    return doc


def write_resume(text: str, path: Path) -> None:
    """Turn a plain-text tailored resume into a Word file."""
    doc = _new_document()
    header, sections = split_sections(text)
    for i, line in enumerate(header):
        para = doc.add_paragraph()
        para.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = para.add_run(line)
        if i == 0:
            run.bold = True
            run.font.size = Pt(18)
    for heading, lines in sections:
        para = doc.add_paragraph()
        para.paragraph_format.space_before = Pt(10)
        para.paragraph_format.keep_with_next = True
        run = para.add_run(heading)
        run.bold = True
        run.font.color.rgb = RGBColor(0x1A, 0x3A, 0x5C)
        new_entry = canonical(heading) in ("EXPERIENCE", "PROJECTS")
        starts_entry = new_entry
        for line in lines:
            if not line:
                starts_entry = new_entry
            elif line.startswith(("- ", "\u2022 ")):
                doc.add_paragraph(line[2:].strip(), style="List Bullet")
                starts_entry = new_entry
            else:
                para = doc.add_paragraph()
                para.add_run(line).bold = starts_entry
                para.paragraph_format.keep_with_next = starts_entry
                starts_entry = False
    doc.save(str(path))


def write_letter(text: str, path: Path) -> None:
    """Turn a plain-text cover letter into a Word file."""
    doc = _new_document()
    for block in re.split(r"\n\s*\n", text.strip()):
        para = doc.add_paragraph(block.strip())
        para.paragraph_format.space_after = Pt(10)
    doc.save(str(path))


def read_text(path: Path) -> str:
    """Plain text of a Word file, including text in tables, in reading order."""
    out: list[str] = []
    for item in Document(str(path)).iter_inner_content():
        if hasattr(item, "rows"):
            out.extend(" | ".join(cell.text for cell in row.cells) for row in item.rows)
        else:
            bullet = "- " if item.style is not None and item.style.name.startswith("List") else ""
            out.append(bullet + item.text)
    return "\n".join(out).strip()


def _to_pdf(docx: Path, pdf: Path) -> bool:
    """Convert with LibreOffice when it is installed. Some sites only accept PDF."""
    office = shutil.which("soffice") or shutil.which("libreoffice")
    for known in (
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
        r"C:\Program Files\LibreOffice\program\soffice.exe",
    ):
        if not office and Path(known).exists():
            office = known
    if not office:
        return False
    with tempfile.TemporaryDirectory() as tmp:
        try:
            # A private LibreOffice profile lets this work while LibreOffice is open
            subprocess.run(
                [office, f"-env:UserInstallation={(Path(tmp) / 'profile').as_uri()}",
                 "--headless", "--convert-to", "pdf", "--outdir", tmp, str(docx)],
                check=True, capture_output=True, timeout=120,
            )
            shutil.move(str(Path(tmp) / docx.with_suffix(".pdf").name), str(pdf))
            return True
        except (subprocess.SubprocessError, OSError):
            logger.warning("Could not convert %s to PDF", docx.name)
            return False


def _folder(job: dict) -> Path:
    key = hashlib.sha256(job["url"].encode()).hexdigest()[:8]
    return config.DOCUMENTS_DIR / f"{_slug(job.get('title') or 'job')}-{key}"


def has_edits(job: dict, full_name: str, kind: str, draft: Path) -> bool:
    """True if the person already changed this document, or if that can't be ruled out."""
    path = _folder(job) / f"{_slug(full_name)}_{kind}.docx"
    if not path.exists():
        return False
    try:
        return bool(learning.find_changes(draft.read_text(encoding="utf-8"), read_text(path)))
    except Exception:  # damaged or locked file: leave it alone
        return True


class ApplicationDocuments:
    """The Word files for one job, and the copies prepared for upload."""

    def __init__(self, job: dict, full_name: str, upload_dir: Path) -> None:
        self.folder = _folder(job)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.upload_dir = upload_dir
        self.name = _slug(full_name)
        self.files: dict[str, Path] = {}
        self.drafts: dict[str, str] = {}
        self.uploads: dict[str, dict[str, Path]] = {}
        self._handed_over: dict[str, str] = {}

        if not job.get("tailored_resume_path"):
            raise ValueError(f"No tailored resume for job: {job.get('title', 'unknown')}")
        self._add(RESUME, Path(job["tailored_resume_path"]).with_suffix(".txt"), write_resume)
        letter = job.get("cover_letter_path")
        if letter and Path(letter).with_suffix(".txt").exists():
            self._add(COVER_LETTER, Path(letter).with_suffix(".txt"), write_letter)

    def _add(self, kind: str, source: Path, writer) -> None:
        path = self.folder / f"{self.name}_{kind}.docx"
        # Keep the person's edits, unless the AI has written a newer version since.
        # Even then, keep the old file next to the new one.
        if path.exists() and source.stat().st_mtime > path.stat().st_mtime:
            path.replace(path.with_name(f"{path.stem}_previous.docx"))
        if not path.exists():
            writer(source.read_text(encoding="utf-8"), path)
        self.files[kind] = path
        self.drafts[kind] = source.read_text(encoding="utf-8")

    def prepare_uploads(self) -> None:
        """Copy the saved Word files to the upload folder, with PDFs where possible."""
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        for kind, path in self.files.items():
            docx = self.upload_dir / path.name
            pdf = docx.with_suffix(".pdf")
            shutil.copyfile(path, docx)
            pdf.unlink(missing_ok=True)  # never leave a PDF of an older version
            self.uploads[kind] = {"docx": docx}
            if _to_pdf(docx, pdf):
                self.uploads[kind]["pdf"] = pdf

    def mark_handed_over(self) -> None:
        """Record that the agent has been given the prepared copies to upload."""
        self._handed_over = {kind: _digest(paths["docx"]) for kind, paths in self.uploads.items()}

    def changed(self) -> list[str]:
        """Documents the person saved after they were last given to the agent."""
        out = []
        for kind, path in self.files.items():
            try:
                same = _digest(path) == self._handed_over.get(kind)
            except OSError:  # locked while Word saves it
                same = False
            if not same:
                out.append(kind.replace("_", " ").lower())
        return out

    def text(self, kind: str) -> str:
        """Text of the prepared copy, or an empty string if there isn't one."""
        paths = self.uploads.get(kind)
        return read_text(paths["docx"]) if paths else ""

    def open(self) -> None:
        """Open the documents in Word, or whatever handles .docx on this computer."""
        for path in self.files.values():
            if platform.system() == "Windows":
                os.startfile(str(path))
            else:
                opener = "open" if platform.system() == "Darwin" else "xdg-open"
                subprocess.Popen([opener, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
