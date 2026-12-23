"""Shared per-file pipeline logic: extract -> classify -> build result fields.

Used by the per-file inner graph (file_nodes.py), which the parallel
batch-driver workers (worker.py) compile once per worker process and invoke
once per file assigned to them.

Extraction JSON and the first-page preview PNG live only in Blob Storage, keyed
by each file's resolved local output-folder name (so re-runs reuse the same blob
path as a prior run's local folder). The copied source document stays local.
"""

from pathlib import Path
from zipfile import BadZipFile

from pywintypes import com_error

import blob_storage
import classifier as classifier_module
import extractor as extractor_module


def _blob_folder(row, local_path):
    extension_folder = extractor_module.extension_subfolder(row["extension"])
    return f"{extension_folder}/{local_path.name}"


def extract_one(row, output_folder, word_extractor, container_client):
    """Resolve the source path and extract first-page text. Returns (blob_path, text, error)."""
    try:
        source_reference = extractor_module.map_drive_path(extractor_module.normalize_path(row["path"]))
        name = extractor_module.source_name(source_reference)
        path = extractor_module.output_path(output_folder, name, source_reference)
        blob_folder = _blob_folder(row, path)
        blob_path = f"{blob_folder}/{Path(name).stem}_extracted.json"

        existing = blob_storage.download_json(container_client, blob_path) if (path / name).is_file() else None
        if (
            isinstance(existing, dict)
            and existing.get("extraction_method") == "word_com"
            and existing.get("extraction_version") == extractor_module.WORD_EXTRACTION_VERSION
        ):
            text = existing["content"]["text_raw"]
        else:
            path.mkdir(parents=True, exist_ok=True)
            extractor_module.write_source_marker(path, source_reference)
            with extractor_module.document_input(source_reference) as input_file:
                if not input_file.is_file():
                    raise FileNotFoundError(f"File not found: {input_file}")
                extractor_module.copy_into_output(input_file, path, name)
            text = word_extractor.extract(path / name)
            data, image_bytes = extractor_module.build_extraction_data(name, source_reference, text)
            blob_storage.upload_json(container_client, blob_path, data)
            if image_bytes is not None:
                blob_storage.upload_bytes(container_client, f"{blob_folder}/first_page.png", image_bytes)
        return blob_path, text, None
    except (
        BadZipFile, OSError, ValueError, RuntimeError, EOFError, KeyError, com_error,
        blob_storage.BlobStorageError,
    ) as exc:
        return None, None, f"Extraction failed: {exc}"


def classify_one(blob_path, classifier, container_client):
    """Classify the already-extracted text stored at blob_path. Returns (classification, error)."""
    try:
        data = blob_storage.download_json(container_client, blob_path)
        if data is None:
            raise classifier_module.ClassificationError(f"Extraction blob not found: {blob_path}")
        data = classifier_module.classify_json(data, classifier)
        blob_storage.upload_json(container_client, blob_path, data)
        return data["classification"], None
    except (classifier_module.ClassificationError, blob_storage.BlobStorageError) as exc:
        return None, f"Classification failed after successful extraction: {exc}"


def build_fields(classification, error):
    """Build the approved result fields matching datahub_writer.APPROVED_FIELD_MAPPING.

    On failure, `error` is also written into Comments (-> comments/remarks), so the
    reason a file failed is visible directly in Postgres, not just in batch_state.db.
    """
    return {
        "DocumentClass": "OMPRecord",
        "RecordTitle": "", "Country": "", "FuelType": "", "Facility": "", "Unit": "",
        "RecordCategory": "Asset Technical Documentation",
        "RecordType": (classification["record_type"] or "NULL") if classification else "",
        "TransAltaNumber": "", "RevisionNumber": "", "RevisionDescription": "", "RelatedNumbers": "",
        "ProjectNumbers": "", "VendorName": "", "VendorNumber": "", "FunctionalLocation": "",
        "Comments": error or "", "RequestRendition": "", "LifecycleState": "", "Children": "",
        "ImportDocumentType": "",
        "Classification Reason": classification["reason"] if classification else "",
        "Confidence": str(classification["confidence"]) if classification else "",
        "Processed": "No" if error else "Yes",
    }
