"""Azure Blob Storage client and small JSON helpers for word_agent's extracted-text
and classification-result artifacts.

Per-file extraction JSON and the final result JSON live only in blob (not on local
disk) - see pipeline.py for where these helpers are called. The copied source
document itself stays local and is never uploaded here.
"""

import json
import os
from pathlib import Path

from azure.core.exceptions import AzureError, ResourceNotFoundError
from azure.storage.blob import BlobServiceClient
from dotenv import dotenv_values

ENV_PATH = Path(__file__).resolve().parent / ".env"
CONTAINER_NAME = "file-processing-logs"


class BlobStorageError(RuntimeError):
    pass


def get_container_client():
    """Build the container client from AZURE_BLOB_STORAGE_ACCOUNT / _KEY in .env."""
    names = ("AZURE_BLOB_STORAGE_ACCOUNT", "AZURE_BLOB_STORAGE_KEY")
    file_values = dotenv_values(ENV_PATH)
    config = {name: os.environ.get(name, file_values.get(name)) for name in names}
    missing = [name for name in names if not config[name] or not config[name].strip()]
    if missing:
        raise BlobStorageError("Missing Azure Blob Storage configuration: " + ", ".join(missing))
    account_url = f"https://{config['AZURE_BLOB_STORAGE_ACCOUNT']}.blob.core.windows.net"
    service_client = BlobServiceClient(account_url=account_url, credential=config["AZURE_BLOB_STORAGE_KEY"])
    return service_client.get_container_client(CONTAINER_NAME)


def verify_container(container_client) -> None:
    """Fail fast if the container is unreachable or missing, before a run starts."""
    try:
        if not container_client.exists():
            raise BlobStorageError(f"Blob container not found: {CONTAINER_NAME}")
    except AzureError as exc:
        raise BlobStorageError(f"Could not reach Blob Storage container {CONTAINER_NAME}: {exc}") from exc


def upload_json(container_client, blob_path: str, data: object) -> None:
    """Upload a JSON-serializable object to blob_path, overwriting any existing blob."""
    try:
        payload = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
        container_client.upload_blob(name=blob_path, data=payload, overwrite=True)
    except AzureError as exc:
        raise BlobStorageError(f"Failed to upload blob {blob_path}: {exc}") from exc


def upload_bytes(container_client, blob_path: str, data: bytes) -> None:
    """Upload raw bytes (e.g. the first-page preview PNG) to blob_path, overwriting any existing blob."""
    try:
        container_client.upload_blob(name=blob_path, data=data, overwrite=True)
    except AzureError as exc:
        raise BlobStorageError(f"Failed to upload blob {blob_path}: {exc}") from exc


def download_json(container_client, blob_path: str):
    """Download and parse blob_path as JSON. Returns None if the blob does not exist."""
    try:
        raw = container_client.download_blob(blob_path).readall()
    except ResourceNotFoundError:
        return None
    except AzureError as exc:
        raise BlobStorageError(f"Failed to download blob {blob_path}: {exc}") from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BlobStorageError(f"Blob {blob_path} is not valid JSON: {exc}") from exc
