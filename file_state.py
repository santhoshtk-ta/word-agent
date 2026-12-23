"""LangGraph state for the per-file inner graph (extract -> classify ->
build_result -> write), compiled once per worker process and invoked once per
file that worker is assigned.
"""

from pathlib import Path
from typing import Optional, TypedDict

import psycopg


class FileState(TypedDict, total=False):
    row: dict
    output_folder: Path
    word_extractor: object
    classifier: object
    connection: Optional[psycopg.Connection]
    container_client: object
    authorize_write: bool
    blob_path: str
    classification: Optional[dict]
    error: Optional[str]
    result: dict
    db_status: str
    write_error: Optional[str]
