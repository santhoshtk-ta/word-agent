# Word Agent — Workflow Documentation

Fully self-contained agent that extracts, classifies, and writes back
classification results for Word documents — **both `.doc` and `.docx`**.
**One entry point: `batch_driver.py`** — it covers everything from a quick
one-file debug run up to the full ~30k-file Postgres backlog, via
`--source`/`--file-id`/`--batch-size`. Everything else in this folder is a
supporting module (see [File map](#file-map)).

> This agent was merged from two previously-separate agents, `doc_agent/` and
> `docx_agent.py`. The original `ClassificationDOC/` and `ClassificationDOCX/`
> pipelines turned out to already be identical in every way that matters —
> same `document_classifier.py` (byte-for-byte), same extraction logic, both
> already accepting either extension — the split into two folders was purely
> organizational, not a technical necessity. See
> [Why DOC and DOCX were merged](#why-doc-and-docx-were-merged).

## Overview, in plain language

Thousands of Word documents (`.doc` and `.docx`) sit on a shared drive, with a
database tracking each one's status. This program reads each file's first
page, asks an AI model what kind of document it is, and saves that answer
back to the database.

- A **manager loop** (`batch_driver.py`) keeps asking the database: "what's
  still not done?" It grabs a batch (up to 1,000 files, `.doc` and `.docx`
  mixed together), hands them out, waits for them to finish, writes a quick
  summary, pauses 5 seconds, then repeats — until there's nothing left.
- **8 workers** process files at the same time. Each gets its *own* copy of
  Word, its own connection to the AI, and its own database connection — so if
  one worker has a problem, it doesn't affect the others.
- For each file, a worker follows the same 4-step recipe: **extract** the
  first page's text, **classify** it with the AI, **package** the result, and
  **write** it to the database. The recipe doesn't care whether the file is
  `.doc` or `.docx` — Word opens either one the same way.
- The extracted text, a preview image, and the final result are saved to
  **Azure Blob Storage** (container `file-processing-logs`), split into a
  `doc/` folder and a `docx/` folder. Only the document itself (the copy Word
  needs to open) stays on local disk — nothing else does.
- A file counts as "done" the moment it's saved to the database — not at the
  end of the whole run. So if the program is stopped or crashes, restarting it
  just skips everything already finished and picks up where it left off,
  automatically.
- A small local notebook (`batch_state.db`) tracks how many times each file
  was attempted (and which extension it was), purely so a human can check
  what happened and so files that keep failing can be set aside instead of
  retried forever.
- Settings like worker count, batch size, and the pause between batches live
  in one file (`config.py`), separate from the rest of the logic.

---

## Overall workflow

```
python batch_driver.py [--source excel|postgres] [--file-id N] [--write]
            │
            ▼
┌───────────────────────── batch_driver.py (one process, plain Python loop) ─────────────────────────┐
│                                                                                                      │
│   loop:                                                                                              │
│     1. fetch_batch()        → ask Postgres (or Excel) for the next up-to-1,000 pending rows          │
│        - .doc and .docx rows are fetched together: WHERE extension = ANY('{.doc,.docx}')             │
│        - excludes file_ids already at --max-attempts (checked against batch_state.db)                │
│        - --source excel / --file-id are one-shot: no rows on the 2nd call, loop exits                │
│     2. if no rows: break out of the loop (backlog drained)                                           │
│     3. pool.map(process_one_file_task, rows)   ───────────────►  dispatched to 8 worker processes    │
│     4. record each result into batch_state.db (file_attempts, with its extension + batches tables)   │
│     5. if --max-batches reached: break                                                                │
│     6. if the batch was full (1,000): sleep --cooldown-seconds, then go back to step 1                │
│                                                                                                      │
└──────────────────────────────────────────────────────────────────────────────────────────────────────┘
                              │                           │                          │
                 (worker 1)   ▼              (worker 2)    ▼           ...  (worker 8) ▼
          ┌────────────────────────┐  ┌────────────────────────┐          ┌────────────────────────┐
          │ own Word COM instance  │  │ own Word COM instance  │          │ own Word COM instance  │
          │ own DocumentClassifier │  │ own DocumentClassifier │   ...    │ own DocumentClassifier │
          │ own Postgres connection│  │ own Postgres connection│          │ own Postgres connection│
          │ own compiled file_graph│  │ own compiled file_graph│          │ own compiled file_graph│
          └────────────┬───────────┘  └────────────┬───────────┘          └────────────┬───────────┘
                       ▼                            ▼                                   ▼
            process_one_file_task(row)   process_one_file_task(row)         process_one_file_task(row)
                       │                            │                                   │
                       ▼                            ▼                                   ▼
            file_graph.invoke({...})      file_graph.invoke({...})           file_graph.invoke({...})
            (see graph diagram below — same 4-step graph, one per file, run inside this worker process,
             regardless of whether the file is .doc or .docx)
```

Each worker is a completely separate OS **process** (not a thread) — created
once by `ProcessPoolExecutor` in `batch_driver.py` and reused for every file
it's assigned for the whole run. That matters because Microsoft Word's COM
automation can't safely be driven by multiple threads sharing one process; by
giving each worker its own process, a hang or crash in one worker's Word
instance can't take down the others.

---

## The per-file graph (`file_graph.py` / `file_nodes.py`)

This is the **only LangGraph graph** in this agent. Each worker compiles its
own copy of it once (in `worker.init_worker`), then calls `.invoke()` on it
once per file it's handed — the outer batch loop above is plain Python, not a
graph.

```mermaid
flowchart TD
    Start(["worker.process_one_file_task(row)"]) --> Extract[extract]
    Extract --> Classify[classify]
    Classify --> BuildResult[build_result]
    BuildResult --> Write[write]
    Write --> End([END])
```

| Node | Function (`file_nodes.py`) | What it does |
|---|---|---|
| `extract` | `node_extract` | Opens the document (via Word COM, using `extractor.py`'s UNC/zip path resolution), pulls out the first page's text, and uploads the extraction JSON + preview PNG to Blob Storage. |
| `classify` | `node_classify` | Downloads that extraction JSON from Blob Storage, sends the text to the Azure OpenAI model (`classifier.py`), adds the classification (with token usage + timing) back into it, and re-uploads it. Skips itself if `extract` already failed. |
| `build_result` | `node_build_result` | Packages the 24 approved result fields into a result object and uploads it to Blob Storage as `<extension>/results/<file_id>_result.json`. Runs even if an earlier step failed, so failures are recorded too. If the upload itself fails, the file is marked as failed for this attempt. |
| `write` | `node_write` | If `--write` was passed, commits the result to Postgres (`datahub_writer.update_record`) and marks `db_status`. Without `--write`, just marks `db_status = "validation_only"`. |

All edges are direct (`extract -> classify -> build_result -> write -> END`);
`classify` and `write` each check `state["error"]`/`"authorize_write"` and
skip their own work rather than needing a conditional edge.

No checkpointer is attached — the graph runs synchronously, start to finish,
entirely within one worker's handling of one file, so there's nothing to
resume mid-file.

---

## Blob Storage layout

Only the **copied source document** (the file Word COM opens) and a tiny
`.source.json` identity marker live on local disk, under
`WORD_Output_batch_<timestamp>/<doc|docx>/<file_stem>/`. Everything else this
agent produces per file — the extracted first-page text, the preview PNG, and
the final classification result — is uploaded to **Azure Blob Storage**
instead, in the `file-processing-logs` container, split the same way:

```
file-processing-logs/
├── doc/
│   ├── <file_stem>/
│   │   ├── <file_stem>_extracted.json   ← first-page text + metadata
│   │   └── first_page.png               ← rendered preview (if text was non-empty)
│   └── results/
│       └── <file_id>_result.json        ← the final 24-field classification result
└── docx/
    ├── <file_stem>/
    │   ├── <file_stem>_extracted.json
    │   └── first_page.png
    └── results/
        └── <file_id>_result.json
```

- `blob_storage.py` holds the client setup (reads `AZURE_BLOB_STORAGE_ACCOUNT`
  / `AZURE_BLOB_STORAGE_KEY` from `.env`) and small `upload_json` /
  `upload_bytes` / `download_json` helpers. `verify_container()` is called
  once at startup, on every run (regardless of `--write`), to fail fast if the
  container is unreachable rather than discovering that partway through a
  1,000-file batch.
- The `<file_stem>` folder name in blob is always identical to the local
  per-file folder's resolved name (including its `__<hash>` suffix if two
  different source paths would otherwise collide on the same stem) — so a
  local folder and its blob counterpart are always easy to match up by name.
- **A caveat on "skip if already extracted":** `extract_one()` only treats a
  file as already-extracted if *both* the local copy and a valid blob
  extraction JSON exist. Since each `batch_driver.py` invocation creates a
  brand-new timestamped local output folder, this check only ever helps
  *within* one run (e.g. if a file is dispatched twice in the same run) — not
  across separate runs. Real resumability across runs still comes entirely
  from Postgres `processing_status`, not from this cache.

---

## Resumability and retries

- **Postgres `processing_status`** is the real source of truth for "is this
  file done." A file is only skipped on future runs once it's been committed
  as `'Yes'`. If `batch_driver.py` is killed at any point — mid-batch, between
  batches, anywhere — restarting it just re-asks Postgres "what's left?" and
  carries on. No separate checkpoint/resume file is needed.
- **`batch_state.db`** (SQLite, local to this machine) separately tracks every
  attempt for every file, across every run, in three tables: `runs`,
  `batches`, `file_attempts` (which now also records each attempt's
  `extension`, so DOC vs DOCX history stays distinguishable even though both
  are processed together). This is what powers `--max-attempts`: a file
  that's failed that many times (default 3) gets excluded from future batches
  until someone investigates, rather than being retried forever.
- **Azure rate limits**: if the AI call gets rate-limited (`openai.RateLimitError`),
  `classifier.py` pauses 16 seconds and retries that one request once, before
  giving up and marking the file as failed for this attempt (see
  `RATE_LIMIT_PAUSE_SECONDS` in `classifier.py`).

---

## Why DOC and DOCX were merged

This agent used to be two separate ones: `doc_agent/` (self-contained, this
folder's ancestor) and `docx_agent.py` (an older single-file style that
reached into `ClassificationDOCX/`). Comparing them directly showed:

- `ClassificationDOC/document_classifier.py` and
  `ClassificationDOCX/document_classifier.py` are **byte-for-byte identical**.
- Both folders' extraction code already validates filenames against
  `(".doc", ".docx")` — i.e. the original pipeline was already written to
  accept either extension, in both folders, before this merge ever happened.
- The only real differences were which Excel workbook each folder defaulted
  to, and the local Excel report's filename — nothing about *how* a file gets
  processed.

Given that, keeping them as two separate agents would only have meant
duplicate code with no real benefit. The one thing genuinely given up by
merging: DOC and DOCX no longer have fully independent failure domains (one
shared process/run/`batch_state.db` history) the way the original 3-agent
design (doc/docx/pptx) intended. `extension` is still tracked per-attempt in
`batch_state.db` specifically to preserve *some* of that separability for
reporting/debugging purposes.

PPTX remains its own separate agent (`agents/pptx_agent.py`) — it genuinely
needs different extraction code (zip/XML parsing, not Word COM), so there's
no equivalent case for merging it in.

---

## Configuration: `config.py`

`--source`, `--source-table`, `--batch-size`, `--workers`,
`--cooldown-seconds`, `--max-attempts`, and `--max-batches` all default from
plain Python constants in `config.py` — edit that file to change the
operational defaults without touching `batch_driver.py`. Every value can
still be overridden per run with its matching CLI flag (CLI always wins).
`--write` and `--file-id` are deliberately **not** in `config.py`: a real
database write should always be an explicit, visible choice made on the
command line for a specific run, never a silent default.

| Constant | Default | CLI flag |
|---|---|---|
| `SOURCE` | `"postgres"` | `--source` |
| `SOURCE_TABLE` | `"vision_quest.temp_1k_analysis"` | `--source-table` |
| `BATCH_SIZE` | `1000` | `--batch-size` |
| `WORKERS` | `8` | `--workers` |
| `COOLDOWN_SECONDS` | `5.0` | `--cooldown-seconds` |
| `MAX_ATTEMPTS` | `3` | `--max-attempts` |
| `MAX_BATCHES` | `None` (unlimited) | `--max-batches` |

---

## File map

| File | Role |
|---|---|
| [batch_driver.py](./batch_driver.py) | **Entry point**: CLI, resource setup (Postgres connection, worker pool, SQLite), the plain-Python outer batch loop. **Run this file.** |
| [config.py](./config.py) | Tunable defaults for `batch_driver.py`'s CLI flags. |
| [worker.py](./worker.py) | Per-worker-process setup (`init_worker`, which also compiles the inner graph) and task function (`process_one_file_task`). |
| [file_graph.py](./file_graph.py) | Builds the per-file `StateGraph` from the node functions in `file_nodes.py`. |
| [file_nodes.py](./file_nodes.py) | One LangGraph node per per-file step (`extract`, `classify`, `build_result`, `write`). |
| [file_state.py](./file_state.py) | `FileState` `TypedDict` shared by the inner graph's nodes. |
| [batch_state.py](./batch_state.py) | SQLite-backed `BatchState`: run/batch/attempt tracking, including each attempt's `extension`. |
| [pipeline.py](./pipeline.py) | Core logic the inner graph's nodes wrap: `extract_one`, `classify_one` (both Blob Storage-aware), `build_fields`. |
| [blob_storage.py](./blob_storage.py) | Azure Blob Storage client + `upload_json` / `upload_bytes` / `download_json` / `verify_container` helpers. Reads `AZURE_BLOB_STORAGE_ACCOUNT` / `AZURE_BLOB_STORAGE_KEY` from `.env`. |
| [source.py](./source.py) | Reads the combined row list from Excel (both `ClassificationDOC/Data/doc_files.xlsx` and `ClassificationDOCX/Data/docx_files.xlsx`) or Postgres (`WHERE extension = ANY(...)`). |
| [classifier.py](./classifier.py) | The LLM definition: Azure OpenAI client, taxonomy/keyword prompt, `classify()` / `classify_json()` (pure in-memory, no file I/O), rate-limit pause-and-retry. |
| [extractor.py](./extractor.py) | `WordExtractor` (Word COM first-page extraction), UNC drive mapping, ZIP-entry resolution, per-file local-folder bookkeeping. Builds extraction data and the preview PNG bytes in memory - `pipeline.py` is what uploads them to Blob Storage. |
| [AssetKeyword/](./AssetKeyword) | Taxonomy (`asset_technical_documentation.json`) and keyword hints (`keywords.json`) used by `classifier.py`. |
| [datahub_writer.py](./datahub_writer.py) | The one Postgres write path: field-name/value validation, `update_record()`'s single-row `UPDATE ... RETURNING`, `.env` config loading. Local copy of the SEND-root file of the same name. |
| [pipeline_output.py](./pipeline_output.py) | `build_result()` - turns a file's classification fields into the 24-field result object (`node_build_result` then uploads it to Blob Storage instead of calling this file's own unused `save_json()`/`ResultOutput`). Local copy of the SEND-root file of the same name. |
| `.env` | This agent's own Azure OpenAI + Postgres + Blob Storage config (`ENDPOINT`, `API_KEY`, `MODEL_NAME`, `host`, `dbname`, `user`, `password`, `AZURE_BLOB_STORAGE_ACCOUNT`, `AZURE_BLOB_STORAGE_KEY`, ...). |
| `batch_state.db` | Created on first run; local SQLite operational log (see above). |

This folder has no code dependency on anything outside it: `datahub_writer.py`
and `pipeline_output.py` are local copies (not imports) of the SEND-root files
of the same name, kept byte-for-byte in sync by hand whenever the root
versions change, so this agent still commits through the same
field-validation/transaction logic as the rest of the pipeline. The only
things still read from outside this folder are the two source Excel files for
`--source excel` (`ClassificationDOC/Data/doc_files.xlsx` and
`ClassificationDOCX/Data/docx_files.xlsx`) - genuine external input data, not
code.


---

## Usage

```powershell
# From the SEND root, with the venv activated:

# Quick one-file debug runs (one-shot, single batch, stops automatically)
python agents\word_agent\batch_driver.py --source excel --batch-size 5 --write
python agents\word_agent\batch_driver.py --source postgres --file-id 3996626 --write   # .doc example
python agents\word_agent\batch_driver.py --source postgres --file-id 1152790 --write   # .docx example

# The full production backlog (both .doc and .docx, mixed together)
python agents\word_agent\batch_driver.py --write
python agents\word_agent\batch_driver.py --write --workers 8 --batch-size 1000 --cooldown-seconds 5
python agents\word_agent\batch_driver.py --write --max-batches 2   # staged rollout: run 2 batches, inspect, then continue
```

---

## Known simplifications

- **No local Excel batch report.** The `DOC_classification_results.xlsx` /
  `DOCX_classification_results.xlsx` writers (`BatchResults` in
  `ClassificationDOC/process_docx.py` / `ClassificationDOCX/process_docx.py`)
  were intentionally not reproduced here. Results are still fully captured
  per-file as JSON, now in Blob Storage (`<extension>/results/<file_id>_result.json`).
- **No LangGraph checkpointer on the per-file inner graph.** It's invoked
  synchronously per file, so there's nothing to resume mid-file; a crash
  simply loses that one file's in-flight attempt (Postgres `processing_status`
  and `batch_state.db`'s attempt history still prevent redoing
  already-committed/over-attempted files on the next run).
- **The write path skips the extra post-commit read-back verification** that a
  more defensive handler could perform (re-selecting the row after `UPDATE` to
  confirm the committed values match). `datahub_writer.update_record()`'s own
  `UPDATE ... RETURNING` + transaction guarantees are still in effect; only the
  *additional* defensive re-read is skipped, to keep `worker.py` lean.
- **Rate-limit handling is a single pause-and-retry**, not adaptive backoff.
  If many files get rate-limited at once (likely, since 8 workers can hit the
  API together), each one independently pauses 16 seconds and retries once;
  there's no shared circuit breaker across workers, and a rate-limited failure
  still counts toward that file's `--max-attempts` budget if the one retry
  also fails.
- **No per-file timing/token metrics log.** `classifier.classify()` already
  computes `classification_seconds` and token usage, and that data already
  rides along inside each `<file>_extracted.json` blob (under
  `"classification"`) - but nothing aggregates it across files into one
  queryable place, and total per-file `elapsed_seconds` (computed in
  `worker.process_one_file_task`) is currently discarded by `batch_driver.py`
  rather than recorded anywhere.
- **A Blob Storage upload failure fails the whole file for that attempt**,
  same as any other extraction/classification error - there's no separate
  retry specifically for transient Blob Storage/network issues (distinct from
  the Azure OpenAI rate-limit retry above).
