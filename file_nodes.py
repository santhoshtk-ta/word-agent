"""LangGraph node functions for the per-file inner graph.

This reuses exactly the same functions the old sequential main.py's nodes.py
once called (pipeline.extract_one / classify_one / build_fields) - just
relocated from "the single sequential entry point" to "what runs once per
file, inside each worker process."
"""

import psycopg

import blob_storage
import extractor as extractor_module
import pipeline as pipeline_module
from datahub_writer import DatahubWriteError, FileIdNotFoundError, update_record
from pipeline_output import build_result


def node_extract(state):
    """Resolve the source path (UNC/zip) and extract first-page text via Word COM."""
    blob_path, _text, error = pipeline_module.extract_one(
        state["row"], state["output_folder"], state["word_extractor"], state["container_client"],
    )
    return {"blob_path": blob_path, "error": error}


def node_classify(state):
    """Classify the extracted text, unless extraction already failed."""
    if state["error"] is not None:
        return {}
    classification, error = pipeline_module.classify_one(
        state["blob_path"], state["classifier"], state["container_client"],
    )
    return {"classification": classification, "error": error}


def node_build_result(state):
    """Build the approved result fields and upload the per-file result JSON to Blob Storage.

    Uploaded under the file's extension folder ('doc'/'docx') results/ subfolder, matching
    the local per-file extraction folders' category split.
    """
    fields = pipeline_module.build_fields(state.get("classification"), state["error"])
    result = build_result(state["row"]["file_id"], fields)
    extension_folder = extractor_module.extension_subfolder(state["row"]["extension"])
    blob_path = f"{extension_folder}/results/{state['row']['file_id']}_result.json"
    try:
        blob_storage.upload_json(state["container_client"], blob_path, result)
        return {"result": result}
    except blob_storage.BlobStorageError as exc:
        error = f"Result upload failed: {exc}"
        fields = pipeline_module.build_fields(state.get("classification"), error)
        return {"result": build_result(state["row"]["file_id"], fields), "error": error}


def node_write(state):
    """Write to Postgres via the shared datahub_writer.py path, if authorized."""
    if not state["authorize_write"]:
        return {"db_status": "validation_only"}
    try:
        update_record(state["connection"], state["result"], authorize_write=True)
        return {"db_status": "updated"}
    except FileIdNotFoundError as exc:
        return {"db_status": "unmatched_file_id", "write_error": str(exc)}
    except DatahubWriteError as exc:
        return {"db_status": "failed", "write_error": str(exc)}
    except psycopg.Error as exc:
        return {"db_status": "failed", "write_error": f"{type(exc).__name__}: {exc}"}
