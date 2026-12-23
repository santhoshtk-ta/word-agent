"""Per-extension processing log: one line per file, appended as each batch
completes. batch_driver.py is the only writer (single process, same as
batch_state.db), so there's no multi-process file-handle contention.

This is deliberately separate from batch_state.db: that database tracks
operational attempt/retry history; these .log files are a plain,
human-readable record of how long each file took and how many tokens its
classification used - one file per extension (doc_processing.log /
docx_processing.log), rather than mixed together.
"""

import logging
from pathlib import Path

LOG_DIR = Path(__file__).resolve().parent
_loggers: dict[str, logging.Logger] = {}
_handlers: dict[str, logging.FileHandler] = {}


def _get_logger(extension: str) -> logging.Logger:
    name = extension.lstrip(".").lower()
    if name not in _loggers:
        logger = logging.getLogger(f"word_agent.{name}")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        handler = logging.FileHandler(LOG_DIR / f"{name}_processing.log", encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s | %(message)s"))
        logger.addHandler(handler)
        _loggers[name] = logger
        _handlers[name] = handler
    return _loggers[name]


def log_file_result(
    extension: str, file_id: int, file_name: str, total_seconds: float,
    input_tokens: int, output_tokens: int,
) -> None:
    """Append one pipe-separated line to <extension>_processing.log for this file."""
    _get_logger(extension).info(
        "file_id=%s | file_name=%s | input_tokens=%s | output_tokens=%s | total_seconds=%.3f",
        file_id, file_name, input_tokens, output_tokens, total_seconds,
    )


def log_batch_summary(
    extension: str, batch_number: int, file_count: int,
    total_input_tokens: int, total_output_tokens: int, total_seconds: float,
) -> None:
    """Append a blank gap, then one summary line, for this extension's share of a
    completed batch. `total_seconds` is the batch's actual wall-clock duration
    (how long it took the worker pool to finish every file in the batch), not a
    sum of each file's own time - those files ran in parallel, not back to back.
    """
    name = extension.lstrip(".").lower()
    handler = _handlers[name]
    handler.stream.write("\n" * 5)
    handler.flush()
    _get_logger(extension).info(
        "BATCH %s SUMMARY | files=%s | total_input_tokens=%s | total_output_tokens=%s | total_seconds=%.3f",
        batch_number, file_count, total_input_tokens, total_output_tokens, total_seconds,
    )
