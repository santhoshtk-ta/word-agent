"""Reads the file list to process, from either Excel or Postgres, into a plain,
source-agnostic list of rows. Downstream nodes never need to know which source
or extension was used - each row carries its own "extension" field.
"""

from pathlib import Path

from openpyxl import load_workbook
from psycopg import sql

from datahub_writer import DatahubWriteError, validate_file_id

ROOT = Path(__file__).resolve().parent.parent.parent
SOURCE_WORKBOOKS = {
    ".doc": ROOT / "ClassificationDOC" / "Data" / "doc_files.xlsx",
    ".docx": ROOT / "ClassificationDOCX" / "Data" / "docx_files.xlsx",
}


def _read_workbook_rows(path, extension, remaining_limit, seen):
    if not path.is_file():
        raise FileNotFoundError(f"Source workbook not found: {path}")
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        rows_iter = workbook.active.iter_rows(values_only=True)
        headers = list(next(rows_iter, ()))
        required = ("File ID", "File Name", "Full File Path")
        if any(headers.count(name) != 1 for name in required):
            raise DatahubWriteError("Source must have unique columns: " + ", ".join(required))
        indexes = {name: headers.index(name) for name in required}
        rows = []
        for row in rows_iter:
            if len(rows) == remaining_limit:
                break
            file_id = validate_file_id(row[indexes["File ID"]])
            file_name = row[indexes["File Name"]]
            file_path = row[indexes["Full File Path"]]
            if file_id in seen:
                raise DatahubWriteError(f"Duplicate source File ID: {file_id}.")
            if not isinstance(file_name, str) or not file_name.strip():
                raise DatahubWriteError(f"Source 'File Name' is missing for File ID {file_id}.")
            if not isinstance(file_path, str) or not file_path.strip():
                raise DatahubWriteError(f"Source 'Full File Path' is missing for File ID {file_id}.")
            seen.add(file_id)
            rows.append({"file_id": file_id, "file_name": file_name, "path": file_path, "extension": extension})
        return rows
    finally:
        workbook.close()


def read_excel_rows(limit):
    """Read up to `limit` rows combined across the DOC and DOCX source workbooks."""
    seen: set[int] = set()
    rows: list[dict] = []
    for extension, path in SOURCE_WORKBOOKS.items():
        if len(rows) >= limit:
            break
        rows.extend(_read_workbook_rows(path, extension, limit - len(rows), seen))
    return rows


def read_postgres_rows(connection, source_table, extensions, limit, file_id=None):
    schema, separator, table = source_table.partition(".")
    if not separator or not schema.strip() or not table.strip():
        raise ValueError("--source-table must be schema-qualified, e.g. vision_quest.temp_1k_analysis")

    if file_id is not None:
        query = sql.SQL(
            "SELECT {file_id}, {file_name}, {path}, {extension} FROM {table} WHERE {file_id} = %s"
        ).format(
            file_id=sql.Identifier("file_id"), file_name=sql.Identifier("file_name"),
            path=sql.Identifier("path"), extension=sql.Identifier("extension"),
            table=sql.Identifier(schema, table),
        )
        with connection.cursor() as cursor:
            cursor.execute(query, (file_id,))
            row = cursor.fetchone()
        if row is None:
            raise RuntimeError(f"File ID {file_id} was not found in {source_table}.")
        if row[3] not in extensions:
            raise ValueError(f"File ID {file_id} has extension {row[3]!r}, expected one of {extensions!r}.")
        candidates = [row]
    else:
        query = sql.SQL(
            "SELECT {file_id}, {file_name}, {path}, {extension} FROM {table} "
            "WHERE {extension} = ANY(%s) AND ({status} IS NULL OR {status} <> %s) "
            "ORDER BY {file_id} LIMIT %s"
        ).format(
            file_id=sql.Identifier("file_id"), file_name=sql.Identifier("file_name"),
            path=sql.Identifier("path"), table=sql.Identifier(schema, table),
            extension=sql.Identifier("extension"), status=sql.Identifier("processing_status"),
        )
        with connection.cursor() as cursor:
            cursor.execute(query, (list(extensions), "Yes", limit))
            candidates = cursor.fetchall()

    rows = []
    seen = set()
    for raw_file_id, file_name, path, extension in candidates:
        current_id = validate_file_id(raw_file_id)
        if (
            current_id in seen
            or not isinstance(file_name, str) or not file_name.strip()
            or not isinstance(path, str) or not path.strip()
        ):
            raise DatahubWriteError(f"Invalid or duplicate Postgres source row for File ID {current_id}.")
        seen.add(current_id)
        rows.append({"file_id": current_id, "file_name": file_name, "path": path, "extension": extension})
    return rows
