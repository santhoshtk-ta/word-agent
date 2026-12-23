"""Update approved Datahub fields from an extension-independent JSON result.

Input: {"File ID": 123, "classification_reason": "...", ...}.
Legacy spreadsheet-style fields inside "result" are also accepted.
Install requirements-datahub.txt before use. The CLI validates without connecting
unless --write is supplied. Module calls require authorize_write=True.
No rows are inserted.
Missing, null, and whitespace-only values leave existing database values intact.
"""

import argparse
import io
import json
import math
import re
import sys
from collections.abc import Mapping
from pathlib import Path

import psycopg
from dotenv.parser import parse_stream
from psycopg import sql
from psycopg.pq import TransactionStatus


APPROVED_FIELD_MAPPING: dict[str, str] = {
    "DocumentClass": "document_class",
    "RecordTitle": "record_title",
    "Country": "country",
    "FuelType": "fuel_type",
    "Facility": "facility",
    "Unit": "unit",
    "RecordCategory": "record_category",
    "RecordType": "record_type",
    "TransAltaNumber": "trans_alta_number",
    "RevisionNumber": "revision_number",
    "RevisionDescription": "revision_description",
    "RelatedNumbers": "related_numbers",
    "ProjectNumbers": "project_numbers",
    "VendorName": "vendor_name",
    "VendorNumber": "vendor_number",
    "FunctionalLocation": "functional_location",
    "Comments": "comments/remarks",
    "RequestRendition": "request_rendition",
    "LifecycleState": "lifecycle_state",
    "Children": "children",
    "ImportDocumentType": "import_document_type",
    "Classification Reason": "classification_reason",
    "Confidence": "confidence",
    "Processed": "processing_status",
}
DEFAULT_ENV_PATH = Path(__file__).resolve().parent / ".env"


class DatahubWriteError(RuntimeError):
    pass


class FileIdNotFoundError(DatahubWriteError):
    pass


def validate_file_id(value: object) -> int:
    if isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+", value.strip()):
        text = value.strip()
        digits = text.lstrip("+-").lstrip("0") or "0"
        if len(digits) > 19:
            raise DatahubWriteError("File ID must be an integer within PostgreSQL bigint range.")
        value = int(("-" if text.startswith("-") else "") + digits)
    if type(value) is not int or not -(2**63) <= value < 2**63:
        raise DatahubWriteError("File ID must be an integer within PostgreSQL bigint range.")
    return value


def prepare_update(document: Mapping[str, object]) -> tuple[int, dict[str, object]]:
    """Validate FILE ID and select only explicitly approved, non-empty fields."""
    if not isinstance(document, Mapping):
        raise DatahubWriteError("JSON must be an object.")
    legacy = "result" in document
    if legacy and "File ID" in document:
        raise DatahubWriteError("JSON cannot contain both flat and nested result formats.")
    result = document.get("result") if legacy else document
    if not isinstance(result, Mapping):
        raise DatahubWriteError("JSON result must be an object.")
    file_id = validate_file_id(result.get("FILE ID") if legacy else result.get("File ID"))
    if not APPROVED_FIELD_MAPPING:
        raise DatahubWriteError("Writes are disabled: approved database field mapping is pending.")

    updates: dict[str, object] = {}
    targets: set[str] = set()
    for source, target in APPROVED_FIELD_MAPPING.items():
        if not isinstance(source, str) or not source.strip() or not isinstance(target, str) or not target.strip():
            raise DatahubWriteError("Approved field mapping contains an invalid field name.")
        if re.sub(r"[^a-z0-9]", "", target.casefold()) == "fileid" or source == "FILE ID":
            raise DatahubWriteError("FILE ID may be used for matching only, never updated.")
        if target in targets:
            raise DatahubWriteError("Approved field mapping contains duplicate database columns.")
        targets.add(target)
        value = result.get(source if legacy else target)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        if type(value) not in (str, int, float, bool) or (
            isinstance(value, float) and not math.isfinite(value)
        ):
            raise DatahubWriteError(f"Unsupported value for result field '{source}'.")
        if target == "item_code":
            if type(value) is not int or not -(2**63) <= value < 2**63:
                raise DatahubWriteError("item_code must be an integer within PostgreSQL bigint range.")
        elif target == "confidence" and type(value) in (int, float):
            value = str(value)
        elif not isinstance(value, str):
            raise DatahubWriteError(f"Result field '{source}' must be text.")
        if isinstance(value, str):
            if "\x00" in value:
                raise DatahubWriteError(f"Result field '{source}' contains a null character.")
            try:
                value.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise DatahubWriteError(f"Result field '{source}' contains invalid Unicode.") from exc
            if target == "processing_status" and len(value) > 5:
                raise DatahubWriteError("processing_status exceeds the database limit of 5 characters.")
        updates[target] = value
    if not updates:
        raise DatahubWriteError("No non-empty approved fields are available to update.")
    return file_id, updates


def update_record(
    connection: psycopg.Connection, document: Mapping[str, object], *, authorize_write: bool = False,
) -> int:
    """Commit one matched update, or roll back; never participate in another transaction."""
    if authorize_write is not True:
        raise DatahubWriteError("Database writes require explicit authorize_write=True.")
    file_id, updates = prepare_update(document)
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise DatahubWriteError("Use an idle connection with no existing transaction.")
    assignments = sql.SQL(", ").join(
        sql.SQL("{} = %s").format(sql.Identifier(column)) for column in updates
    )
    statement = sql.SQL(
        'UPDATE {} SET {} WHERE {} = %s RETURNING {}'
    ).format(
        sql.Identifier("vision_quest", "temp_1k_analysis"),
        assignments,
        sql.Identifier("file_id"),
        sql.Identifier("file_id")
    )
    with connection.transaction():
        with connection.cursor() as cursor:
            cursor.execute(statement, [*updates.values(), file_id])
            rows = cursor.fetchmany(2)
            if not rows:
                raise FileIdNotFoundError(f"FILE ID {file_id} was not found; no row was updated.")
            if len(rows) != 1 or len(rows[0]) != 1 or rows[0][0] != file_id:
                raise DatahubWriteError("Expected exactly one matching FILE ID; update rolled back.")
    return file_id


def load_database_config(env_path: Path = DEFAULT_ENV_PATH) -> dict[str, str]:
    """Read only PostgreSQL keys, including the current comma-terminated .env entries."""
    names = {"host", "port", "dbname", "user", "password", "connect_timeout", "sslmode"}
    lines = []
    for line in env_path.read_text(encoding="utf-8-sig").splitlines():
        match = re.match(r"^\s*([a-z_]+)\s*=\s*(.*)$", line)
        if match and match.group(1) in names:
            value = match.group(2).strip()
            if value.endswith(","):
                value = value[:-1].rstrip()
            lines.append(f"{match.group(1)}={value}")
    values: dict[str, str] = {}
    for binding in parse_stream(io.StringIO("\n".join(lines))):
        if binding.error or binding.key is None or binding.value is None:
            raise DatahubWriteError("Invalid database configuration syntax.")
        if binding.key in values:
            raise DatahubWriteError(f"Duplicate database configuration: {binding.key}.")
        values[binding.key] = binding.value
    missing = [key for key in ("host", "dbname", "user", "password") if not values.get(key, "").strip()]
    if missing:
        raise DatahubWriteError("Missing database configuration: " + ", ".join(missing))
    config = values
    for key, default, maximum in (("port", "5432", 65535), ("connect_timeout", "15", 120)):
        value = config.get(key, default)
        if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= maximum:
            raise DatahubWriteError(f"Invalid database configuration: {key}.")
        config[key] = value
    return config


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise DatahubWriteError(f"Duplicate JSON field: {key}.")
        result[key] = value
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("json_path", type=Path, help="Per-file result JSON.")
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_PATH)
    parser.add_argument("--write", action="store_true", help="Explicitly authorize one database update.")
    args = parser.parse_args(argv)
    try:
        with args.json_path.open(encoding="utf-8-sig") as file:
            document = json.load(file, object_pairs_hook=_unique_json_object)
        if not isinstance(document, dict):
            raise DatahubWriteError("JSON must be an object.")
        file_id, updates = prepare_update(document)
        if not args.write:
            print(json.dumps({
                "mode": "validation_only",
                "file_id": file_id,
                "target": "vision_quest.temp_1k_analysis",
                "columns": list(updates),
                "database_connected": False,
            }))
            return 0
        config = load_database_config(args.env_file)
        with psycopg.connect(
            **config, autocommit=True,
            options="-c statement_timeout=30000 -c lock_timeout=5000",
        ) as connection:
            updated_id = update_record(connection, document, authorize_write=True)
        print(json.dumps({"mode": "committed", "file_id": updated_id, "rows_updated": 1}))
        return 0
    except psycopg.Error as exc:
        print(
            f"Database operation failed ({type(exc).__name__}, SQLSTATE={exc.sqlstate}); "
            "no success confirmed. Connection details omitted.",
            file=sys.stderr,
        )
        return 1
    except (DatahubWriteError, OSError, ValueError) as exc:
        print(f"Datahub update failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
