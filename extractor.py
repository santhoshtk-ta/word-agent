"""Extraction logic for the DOC agent: Word COM first-page text extraction, UNC/zip
path resolution, and per-file output-folder bookkeeping.

The copied source document stays on local disk (inside the per-file output folder);
the extraction JSON and first-page preview PNG this module builds are uploaded to
Azure Blob Storage instead (see blob_storage.py and pipeline.py) rather than written
here - this module only ever builds that data in memory.
"""

import hashlib
import json
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

import win32com.client

WORD_EXTRACTION_VERSION = 1
UNC_ROOT = "\\\\CGYDPT05\\vision quest$\\"
MAPPED_ROOT = "W:\\"


def normalize_path(path_str):
    """Convert a single-backslash UNC prefix (as some sources store it) to double-backslash."""
    if isinstance(path_str, str) and path_str.startswith("\\") and not path_str.startswith("\\\\"):
        return "\\" + path_str
    return path_str


def map_drive_path(path):
    for root in (UNC_ROOT, UNC_ROOT[1:]):
        if path.casefold().startswith(root.casefold()):
            return MAPPED_ROOT + path[len(root):]
    return path


def _same_source(left, right):
    return os.path.normcase(os.path.normpath(map_drive_path(left))) == os.path.normcase(
        os.path.normpath(map_drive_path(right))
    )


def source_name(source_reference):
    """Resolve the real filename for a plain path or a '<archive>!/<member> [zip-entry-N]' reference."""
    _, separator, member = source_reference.partition("!/")
    if separator:
        match = re.search(r" \[zip-entry-(\d+)\]$", member)
        if not match:
            raise ValueError(f"Missing ZIP entry index: {source_reference}")
        name = PurePosixPath(member[:match.start()]).name
    else:
        name = Path(source_reference).name
    if not name or Path(name).name != name or Path(name).suffix.lower() not in (".doc", ".docx"):
        raise ValueError(f"Invalid DOC/DOCX filename in source: {source_reference}")
    return name


def extension_subfolder(extension):
    """Map a '.doc'/'.docx' extension to its top-level output folder name: 'doc'/'docx'."""
    return extension.lstrip(".").lower()


def output_path(output_folder, filename, source_reference):
    """Find (or create a fresh) per-file output folder, reusing one already matching this source.

    Nested one level under the file's extension ('doc'/'docx'), so each file falls under its
    own category instead of a single flat folder shared by both extensions.
    """
    stem = Path(filename).stem.strip()
    base = Path(output_folder) / extension_subfolder(Path(filename).suffix)
    digest = hashlib.sha256(os.path.normcase(source_reference).encode("utf-8")).hexdigest()[:16]
    for candidate in (base / stem, base / f"{stem}__{digest}"):
        if not candidate.exists():
            return candidate
        marker = candidate / ".source.json"
        result = candidate / f"{stem}_extracted.json"
        identity_path = marker if marker.is_file() else result
        if identity_path.is_file():
            with identity_path.open(encoding="utf-8") as file:
                identity = json.load(file)
            if isinstance(identity, dict) and isinstance(identity.get("file_path"), str):
                if _same_source(identity["file_path"], source_reference):
                    return candidate
    raise ValueError(f"Output folder collision for {source_reference}")


@contextmanager
def document_input(source_reference):
    """Yield a local path for a plain path or extract one ZIP member to a temp file."""
    archive_path, separator, member = source_reference.partition("!/")
    if not separator:
        yield Path(archive_path)
        return
    match = re.search(r" \[zip-entry-(\d+)\]$", member)
    if not match:
        raise ValueError(f"Missing ZIP entry index: {source_reference}")
    index = int(match.group(1)) - 1
    member = member[:match.start()]
    with ZipFile(archive_path) as archive, tempfile.TemporaryDirectory() as temp_dir:
        entries = archive.infolist()
        if index < 0 or index >= len(entries) or entries[index].filename != member:
            raise ValueError(f"ZIP entry index or name does not match: {source_reference}")
        local_path = Path(temp_dir) / PurePosixPath(member).name
        with archive.open(entries[index]) as source, local_path.open("wb") as target:
            shutil.copyfileobj(source, target)
        yield local_path


def write_source_marker(path, source_reference):
    with (path / ".source.json").open("w", encoding="utf-8") as file:
        json.dump({"file_path": source_reference}, file, ensure_ascii=False)


def copy_into_output(input_file, path, filename):
    """Copy the resolved input file into the output folder atomically."""
    destination = path / filename
    with tempfile.TemporaryDirectory(dir=path) as temp_dir:
        temporary_copy = Path(temp_dir) / filename
        shutil.copy2(input_file, temporary_copy)
        os.replace(temporary_copy, destination)
    return destination


def _word_text(text):
    text = text.translate(str.maketrans({"\r": "\n", "\x0b": "\n", "\x0c": "\n", "\x0e": "\n"}))
    return "".join(char for char in text if ord(char) >= 32 or char in "\n\t").strip()


def _shape_text(shape):
    if shape.Type == 6:
        return [part for child in shape.GroupItems for part in _shape_text(child)]
    if shape.Type in (1, 17) and shape.TextFrame.HasText:
        return [_word_text(shape.TextFrame.TextRange.Text)]
    return []


class WordExtractor:
    """Use one independent Word instance to extract first-page text."""

    def __enter__(self):
        self.word = win32com.client.DispatchEx("Word.Application")
        try:
            if self.word.Documents.Count:
                raise RuntimeError("The Word automation instance already contains open documents.")
            self.word.Visible = False
            self.word.DisplayAlerts = 0
            self.word.AutomationSecurity = 3
            self.word.Options.UpdateLinksAtOpen = False
        except Exception:
            if self.word.Documents.Count == 0:
                self.word.Quit(SaveChanges=0)
            raise
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.word.Quit(SaveChanges=0)

    def extract(self, file_path):
        document = self.word.Documents.Open(
            str(Path(file_path).resolve()), ReadOnly=True, AddToRecentFiles=False,
            Visible=False, ConfirmConversions=False, NoEncodingDialog=True,
        )
        try:
            pages = document.ComputeStatistics(2)
            start = document.Content.Start
            end = document.GoTo(What=1, Which=1, Count=2).Start if pages > 1 else document.Content.End
            if pages < 1 or end <= start:
                raise RuntimeError("Word could not determine the first-page boundary.")

            section = document.Sections(1)
            header_type = 2 if section.PageSetup.DifferentFirstPageHeaderFooter else 1
            header = section.Headers(header_type)
            footer = section.Footers(header_type)
            header_text = [_word_text(header.Range.Text)]
            footer_text = [_word_text(footer.Range.Text)]
            for shape in header.Shapes:
                header_text.extend(_shape_text(shape))
            for shape in footer.Shapes:
                footer_text.extend(_shape_text(shape))
            body_text = [_word_text(document.Range(Start=start, End=end).Text)]
            for shape in document.Shapes:
                if shape.Anchor.Information(3) == 1:
                    body_text.extend(_shape_text(shape))
            return "\n".join(part for part in header_text + body_text + footer_text if part)
        finally:
            document.Close(SaveChanges=0)


def create_text_as_image(text):
    """Fallback preview: render the extracted text onto a PNG. Returns PNG bytes, or None."""
    try:
        import io

        from PIL import Image, ImageDraw, ImageFont

        if not text:
            return None
        image = Image.new("RGB", (1200, 1600), color="white")
        draw = ImageDraw.Draw(image)
        try:
            font = ImageFont.truetype("arial.ttf", 11)
        except OSError:
            font = ImageFont.load_default()

        y = 50
        for line in text.split("\n"):
            if y > 1550:
                break
            line = line.strip()
            if line:
                for chunk in [line[i:i + 100] for i in range(0, len(line), 100)]:
                    if y > 1550:
                        break
                    draw.text((40, y), chunk, fill="black", font=font)
                    y += 25
            else:
                y += 10
        buffer = io.BytesIO()
        image.save(buffer, "PNG")
        return buffer.getvalue()
    except Exception as exc:
        print(f"    - Text-preview rendering failed: {exc}")
        return None


def build_extraction_data(filename, source_reference, text):
    """Build the extraction result dict and optional first-page preview PNG bytes.

    Returns (data, image_bytes_or_None). Neither is written to local disk here -
    see pipeline.py / blob_storage.py for where these get uploaded to Blob Storage.
    """
    image_bytes = create_text_as_image(text)
    text_lines = [line.strip() for line in text.split("\n") if line.strip()]
    data = {
        "filename": filename,
        "file_path": source_reference,
        "extraction_time": datetime.now().isoformat(),
        "extraction_method": "word_com",
        "extraction_version": WORD_EXTRACTION_VERSION,
        "content": {
            "text_raw": text,
            "text_lines": text_lines,
            "text_clean": " ".join(text_lines),
            "text_length": len(text),
        },
        "image_rendered": image_bytes is not None,
        "image_type": "text_preview" if image_bytes is not None else None,
    }
    return data, image_bytes

