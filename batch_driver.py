"""Word document (.doc/.docx) classification pipeline - the single entry point
for this agent, from a quick one-file debug run up to the full ~30k-file
Postgres backlog covering both DOC and DOCX files.

Processes files in batches of up to --batch-size (default from config.py:
1,000), with up to --workers files processed in parallel per batch (default
8), and a --cooldown-second pause between full batches (to respect Azure
OpenAI rate limits). --source excel and --file-id make this a one-shot
single-batch run, for small/debug use cases.

.doc and .docx are processed together in the same mixed batches (one query
fetches both), since the underlying extraction (Word COM) and classification
logic is identical for both - the original ClassificationDOC/ and
ClassificationDOCX/ folders' code already accepted either extension; this
agent was merged from the earlier separate doc_agent/ once that became clear.

All the tunables above (source, source_table, batch_size, workers,
cooldown_seconds, max_attempts, max_batches) default from config.py in this
folder - edit that file to change the defaults without touching the rest of
this script, or override any of them per run with the matching CLI flag.
--write and --file-id are deliberately not in config.py: a real database write
should always be an explicit, visible per-run choice.

The outer fetch -> dispatch -> record -> cooldown -> repeat loop here is plain
Python control flow - there's no real branching/state-machine complexity
beyond "is there more work," so a LangGraph graph only added ceremony (a
recursion-limit workaround, state holding non-serializable objects) without
real benefit. The per-file pipeline (extract -> classify -> build_result ->
write) IS still a LangGraph graph (file_graph.py/file_nodes.py), compiled once
per worker process and invoked once per file - see worker.py.

The actual 8-way parallelism is an explicit ProcessPoolExecutor, built once
here and reused for the whole run, because Word COM automation needs real
OS-process isolation rather than threads sharing one interpreter.

Resumability: if this driver is interrupted and restarted, it simply re-queries
Postgres for whatever is still not processing_status='Yes' and continues - no
separate resume state is required for correctness. A local SQLite database
(batch_state.py) additionally tracks per-file attempt history (including which
extension each file was) and batch summaries, purely for operational
visibility and the in-run retry cap (a file that fails --max-attempts times in
this run is skipped for the rest of this run and reported at the end).

Only this main process writes to Postgres's row-selection queries and to the
SQLite file; the 4-8 worker processes only extract, classify, and write their
own assigned file's Postgres row, then return a small result back here.

Examples:
  python agents\\word_agent\\batch_driver.py --source excel --batch-size 5 --write
  python agents\\word_agent\\batch_driver.py --source postgres --file-id 3996626 --write
  python agents\\word_agent\\batch_driver.py --write
  python agents\\word_agent\\batch_driver.py --write --workers 8 --batch-size 1000 --cooldown-seconds 5
"""

import argparse
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent

import psycopg

import blob_storage
from datahub_writer import APPROVED_FIELD_MAPPING, DatahubWriteError, load_database_config

from batch_state import BatchState
import config
import file_log
import source as source_module
from worker import init_worker, process_one_file_task

EXTENSIONS = (".doc", ".docx")


def verify_destination(connection) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema=%s AND table_name=%s",
            ("vision_quest", "temp_1k_analysis"),
        )
        available = {row[0] for row in cursor.fetchall()}
    missing = (set(APPROVED_FIELD_MAPPING.values()) | {"file_id"}) - available
    if missing:
        raise DatahubWriteError("Database columns missing: " + ", ".join(sorted(missing)))


def fetch_batch(args, connection, state_db, fetched_once: bool) -> list[dict]:
    """Fetch the next batch of pending rows, excluding files already at --max-attempts.

    --source excel and --file-id are one-shot: there's no "remaining backlog"
    concept to repeatedly re-query for either, so once a batch has been
    fetched for them, every later call returns no rows.
    """
    one_shot = args.source == "excel" or args.file_id is not None
    if one_shot and fetched_once:
        return []
    if args.source == "excel":
        rows = source_module.read_excel_rows(args.batch_size)
    else:
        rows = source_module.read_postgres_rows(
            connection, args.source_table, EXTENSIONS, args.batch_size, file_id=args.file_id,
        )
    return [row for row in rows if state_db.attempt_count(row["file_id"]) < args.max_attempts]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", choices=("excel", "postgres"), default=config.SOURCE)
    parser.add_argument("--source-table", default=config.SOURCE_TABLE)
    parser.add_argument(
        "--file-id", type=int, default=None,
        help="Process exactly this File ID (requires --source postgres); the run stops after that one batch.",
    )
    parser.add_argument("--batch-size", type=int, default=config.BATCH_SIZE)
    parser.add_argument("--workers", type=int, default=config.WORKERS)
    parser.add_argument("--cooldown-seconds", type=float, default=config.COOLDOWN_SECONDS)
    parser.add_argument("--max-attempts", type=int, default=config.MAX_ATTEMPTS)
    parser.add_argument(
        "--max-batches", type=int, default=config.MAX_BATCHES,
        help="Stop after this many batches even if the backlog is not empty (useful for staged rollouts).",
    )
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    if args.file_id is not None and args.source != "postgres":
        parser.error("--file-id requires --source postgres")
    if not 1 <= args.workers <= 32:
        parser.error("--workers must be between 1 and 32")
    if not 1 <= args.batch_size <= 5000:
        parser.error("--batch-size must be between 1 and 5000")
    if args.max_batches is not None and args.max_batches < 1:
        parser.error("--max-batches must be at least 1")

    output_folder = AGENT_DIR / f"WORD_Output_batch_{datetime.now():%Y%m%d_%H%M%S}"
    output_folder.mkdir(parents=True, exist_ok=False)

    state_db = BatchState()
    connection = None
    pool = None
    run_id = None
    try:
        if args.source == "postgres" or args.write:
            connection = psycopg.connect(
                **load_database_config(), autocommit=True,
                options="-c statement_timeout=30000 -c lock_timeout=5000",
            )
        if args.write:
            verify_destination(connection)
        blob_storage.verify_container(blob_storage.get_container_client())

        run_id = state_db.start_run(output_folder, args.workers)
        pool = ProcessPoolExecutor(
            max_workers=args.workers, initializer=init_worker, initargs=(output_folder, args.write),
        )

        batch_number = 0
        total_succeeded = total_failed = 0
        fetched_once = False
        while True:
            rows = fetch_batch(args, connection, state_db, fetched_once)
            fetched_once = True
            if not rows:
                break
            batch_number += 1
            state_db.start_batch(run_id, batch_number, len(rows))
            print(f"[Batch {batch_number}] Dispatching {len(rows)} files across {args.workers} workers...")

            succeeded = failed = 0
            extension_totals: dict[str, dict[str, float]] = {}
            batch_started = time.perf_counter()
            for row, result in zip(rows, pool.map(process_one_file_task, rows)):
                ok = result["db_status"] in ("updated", "validation_only") and not result["pipeline_error"]
                state_db.record_attempt(
                    row["file_id"], run_id, row["extension"],
                    status="success" if ok else "failed",
                    error=result["pipeline_error"] or result["write_error"],
                )
                file_log.log_file_result(
                    row["extension"], row["file_id"], row["file_name"],
                    result["elapsed_seconds"], result["input_tokens"], result["output_tokens"],
                )
                totals = extension_totals.setdefault(
                    row["extension"], {"files": 0, "input_tokens": 0, "output_tokens": 0},
                )
                totals["files"] += 1
                totals["input_tokens"] += result["input_tokens"]
                totals["output_tokens"] += result["output_tokens"]
                succeeded += int(ok)
                failed += int(not ok)
            # Wall-clock time for the whole batch, shared across every extension's summary
            # line below - the files ran concurrently across args.workers processes, so
            # summing each file's own elapsed_seconds would overstate how long this batch
            # actually took.
            batch_seconds = time.perf_counter() - batch_started
            for extension, totals in extension_totals.items():
                file_log.log_batch_summary(
                    extension, batch_number, totals["files"],
                    totals["input_tokens"], totals["output_tokens"], batch_seconds,
                )
            total_succeeded += succeeded
            total_failed += failed
            state_db.finish_batch(run_id, batch_number, succeeded, failed)
            print(f"[Batch {batch_number}] Done: {succeeded} succeeded, {failed} failed.")

            if args.max_batches is not None and batch_number >= args.max_batches:
                break
            if len(rows) == args.batch_size:
                time.sleep(args.cooldown_seconds)

        state_db.end_run(run_id, status="completed")
        print(
            f"Run complete: {total_succeeded} succeeded, {total_failed} failed "
            f"across {batch_number} batches.\nOutput folder: {output_folder}"
        )
        return 0 if total_failed == 0 else 1
    except KeyboardInterrupt:
        if run_id is not None:
            state_db.end_run(run_id, status="interrupted")
        print("Batch driver interrupted; rerun this command to resume.", file=sys.stderr)
        return 1
    except psycopg.Error as exc:
        if run_id is not None:
            state_db.end_run(run_id, status="interrupted")
        print(f"Database operation failed: {type(exc).__name__}; SQLSTATE={exc.sqlstate}.", file=sys.stderr)
        return 1
    except (DatahubWriteError, OSError, ValueError, RuntimeError) as exc:
        if run_id is not None:
            state_db.end_run(run_id, status="interrupted")
        print(f"Batch driver failed: {exc}", file=sys.stderr)
        return 1
    finally:
        state_db.close()
        if pool is not None:
            pool.shutdown(wait=True)
        if connection is not None:
            connection.close()


if __name__ == "__main__":
    sys.exit(main())
