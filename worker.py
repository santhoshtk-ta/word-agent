"""Per-worker-process setup and task function for the parallel batch driver.

Each worker process opens its own Word COM instance, classifier, and Postgres
connection exactly once (via init_worker), then reuses them for every file the
process pool assigns to it for the lifetime of the run - so COM/API/connection
startup cost is paid once per worker, not once per file. Each worker also
compiles its own per-file inner graph (file_graph.py) once, and invokes it
once per file.
"""

import atexit
import time
from pathlib import Path

import psycopg

from datahub_writer import load_database_config

import blob_storage
import classifier as classifier_module
from extractor import WordExtractor
from file_graph import build_file_graph

_worker_state: dict = {}


def init_worker(output_folder, authorize_write: bool) -> None:
    """Runs once when each pool worker process starts."""
    word_extractor = WordExtractor().__enter__()
    classifier = classifier_module.DocumentClassifier.from_environment()
    container_client = blob_storage.get_container_client()
    connection = psycopg.connect(
        **load_database_config(), autocommit=True,
        options="-c statement_timeout=30000 -c lock_timeout=5000",
    )
    _worker_state.update(
        word_extractor=word_extractor, classifier=classifier, connection=connection,
        container_client=container_client,
        output_folder=Path(output_folder), authorize_write=authorize_write,
        file_graph=build_file_graph(),
    )

    def _cleanup():
        try:
            word_extractor.__exit__(None, None, None)
        finally:
            connection.close()

    atexit.register(_cleanup)


def process_one_file_task(row: dict) -> dict:
    """Runs once per file, inside whichever worker process the pool assigns it to."""
    started = time.perf_counter()
    result_state = _worker_state["file_graph"].invoke({
        "row": row,
        "output_folder": _worker_state["output_folder"],
        "word_extractor": _worker_state["word_extractor"],
        "classifier": _worker_state["classifier"],
        "connection": _worker_state["connection"],
        "container_client": _worker_state["container_client"],
        "authorize_write": _worker_state["authorize_write"],
    })
    classification = result_state.get("classification")
    return {
        "file_id": row["file_id"],
        "file_name": row["file_name"],
        "pipeline_error": result_state.get("error"),
        "db_status": result_state["db_status"],
        "write_error": result_state.get("write_error"),
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "input_tokens": classification.get("input_tokens", 0) if classification else 0,
        "output_tokens": classification.get("output_tokens", 0) if classification else 0,
    }
