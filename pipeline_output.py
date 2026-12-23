"""Save 27-field result JSON and optionally update the matching Datahub row.

Blank values stay blank in JSON and are omitted from database updates. The
literal "NULL" is preserved. Raw extraction JSON and Excel remain independent.
"""

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from psycopg import sql

from datahub_writer import (
    APPROVED_FIELD_MAPPING,
    DatahubWriteError,
    FileIdNotFoundError,
    prepare_update,
    update_record,
    validate_file_id,
)


def save_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False,
    ) as file:
        temporary = Path(file.name)
        try:
            json.dump(data, file, indent=2, ensure_ascii=False, allow_nan=False)
            file.write("\n")
        except (TypeError, ValueError):
            file.close()
            temporary.unlink()
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def build_result(file_id: object, fields: dict[str, object]) -> dict[str, object]:
    result: dict[str, object] = {"File ID": validate_file_id(file_id)}
    for source, target in APPROVED_FIELD_MAPPING.items():
        if source not in fields:
            raise DatahubWriteError(f"Pipeline result is missing '{source}'.")
        value = fields[source]
        result[target] = "" if value is None else value
    prepare_update(result)
    return result


class ResultOutput:
    def __init__(
        self, folder: Path, *, connection: psycopg.Connection | None = None,
        authorize_write: bool = False,
    ):
        if authorize_write and connection is None:
            raise DatahubWriteError("A database connection is required for authorized writes.")
        if connection is not None and not authorize_write:
            raise DatahubWriteError("A database connection requires explicit write authorization.")
        self.folder = folder
        self.connection = connection
        self.authorize_write = authorize_write
        self.entries: list[dict[str, object]] = []
        self.seen: set[int] = set()
        self.log_path = folder / "db_write_log.json"
        self.flush()

    def flush(self) -> None:
        save_json(self.log_path, {
            "target": "vision_quest.temp_1k_analysis",
            "write_authorized": self.authorize_write,
            "summary": {
                "files": len(self.entries),
                "updated": sum(e["status"] == "updated" for e in self.entries),
                "unmatched_file_ids": sum(e["status"] == "unmatched_file_id" for e in self.entries),
                "failed": sum(e["status"] == "failed" for e in self.entries),
            },
            "entries": self.entries,
        })

    def __call__(self, file_id: object, fields: dict[str, object]) -> None:
        result = build_result(file_id, fields)
        validated_id = validate_file_id(result["File ID"])
        if validated_id in self.seen:
            raise DatahubWriteError(f"Duplicate File ID in this run: {validated_id}.")
        self.seen.add(validated_id)
        path = self.folder / "results" / f"{validated_id}_result.json"
        save_json(path, result)
        _, updates = prepare_update(result)
        entry: dict[str, object] = {
            "file_id": validated_id,
            "result_json": str(path),
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "status": "pending" if self.authorize_write else "validation_only",
            "processing_status": result["processing_status"],
            "columns": list(updates),
            "rows_updated": 0,
            "commit_confirmed": False,
        }
        self.entries.append(entry)
        self.flush()
        if self.connection is None:
            return
        try:
            update_record(self.connection, result, authorize_write=self.authorize_write)
            entry["commit_confirmed"] = True
            entry["rows_updated"] = 1
            with self.connection.cursor() as cursor:
                cursor.execute(
                    sql.SQL('SELECT {} FROM {} WHERE {} = %s').format(
                        sql.SQL(", ").join(sql.Identifier(c) for c in updates),
                        sql.Identifier("vision_quest", "temp_1k_analysis"),
                        sql.Identifier("file_id"),
                    ),
                    [validated_id],
                )
                row = cursor.fetchone()
            if row is None or tuple(updates.values()) != tuple(row):
                raise DatahubWriteError("Post-commit verification did not match the saved JSON.")
            entry["status"] = "updated"
            entry["verified"] = True
        except FileIdNotFoundError as exc:
            entry["status"] = "unmatched_file_id"
            entry["error"] = str(exc)
        except psycopg.Error as exc:
            entry["status"] = "failed"
            entry["error"] = f"{type(exc).__name__}; SQLSTATE={exc.sqlstate}; connection details omitted."
        except DatahubWriteError as exc:
            entry["status"] = "failed"
            entry["error"] = str(exc)
        self.flush()
        if entry["status"] != "updated":
            import sys

            print(f"Database result for File ID {validated_id}: {entry['error']}", file=sys.stderr)
