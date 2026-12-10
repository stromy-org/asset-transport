"""Domain-agnostic asset transport for Stromy MCP servers.

Three primitives shared by every MCP that moves large binaries or maintains a
durable record beside them:

- :class:`AssetStore` — content-addressed inbound store: ``put(bytes) -> sha256``,
  ``fetch(sha256) -> bytes`` (handles in, not inline base64).
- :func:`deliver_artifact` — outbound delivery ladder returning a
  :class:`DeliveryResult` (URLs/handles out, not raw blobs).
- :func:`publish_artifact` / :func:`mint_download_url` — run-scoped publication
  for hosted workflow runs. Deliberately separate from ``deliver_artifact``:
  publication returns a URL-free :class:`PublishedArtifact` descriptor that is
  safe to persist, and a fresh short-lived URL is minted per authorized read, so
  a completed run never becomes unfetchable when a stored SAS expires.
- the workspace-storage primitives (:func:`ensure_folder`, :func:`create_file_once`,
  :func:`get_file_metadata`, :func:`read_file`, :func:`list_children`) — safe
  read / list / create-only Drive operations for an immutable, client-readable
  project ledger, plus :func:`delete_item` and :func:`move_item`, which change
  an existing item only when it still carries the eTag the caller previewed.
  The ledger is create-only **by design** (immutability makes a
  retry a no-op), not because Graph lacks a conditional write — it has one, and
  :func:`deliver_artifact` uses it as the co-edit guard (``base_version`` /
  ``base_sha256`` / ``force``, refusing with a :class:`StaleBaseConflict`).

The library is domain-agnostic: it knows nothing about pptx/pdf keys, charters,
or clients. Callers map :class:`DeliveryResult` into their own result shapes and
enforce any tenant scoping themselves (see :func:`tenant_key`).
"""

from __future__ import annotations

from .delivery import (
    CONFLICT_REASONS,
    DEFAULT_COMPARE_READ_MAX_BYTES,
    DEFAULT_READ_MAX_BYTES,
    LIST_CHILDREN_MAX_LIMIT,
    LIST_VERSIONS_MAX_LIMIT,
    DeliveryResult,
    DriveItemInfo,
    FileNotFound,
    FileVersionInfo,
    GraphRequestError,
    IdempotencyCollision,
    ItemChanged,
    NameTaken,
    OutputStoreError,
    SharePointFileRef,
    SharePointLockedError,
    SharePointTarget,
    StaleBaseConflict,
    TargetNotAllowed,
    UnsafePath,
    WorkspaceStorageError,
    cancel_upload_session,
    create_file_once,
    delete_item,
    deliver,
    deliver_artifact,
    deliver_to_sharepoint,
    ensure_folder,
    get_file_metadata,
    list_children,
    list_file_versions,
    move_item,
    push_to_url,
    read_file,
    validate_upload_target,
)
from .exceptions import DependencyError, StromyAssetTransportError
from .keys import tenant_key
from .publication import (
    PublishedArtifact,
    artifact_blob_key,
    mint_download_url,
    publish_artifact,
)
from .store import ASSET_CLASSES, CLASS_RANK, AssetStore, AssetStoreError, class_outranks

__version__ = "0.11.0"

__all__ = [
    "ASSET_CLASSES",
    "CLASS_RANK",
    "CONFLICT_REASONS",
    "DEFAULT_COMPARE_READ_MAX_BYTES",
    "DEFAULT_READ_MAX_BYTES",
    "LIST_CHILDREN_MAX_LIMIT",
    "LIST_VERSIONS_MAX_LIMIT",
    "AssetStore",
    "AssetStoreError",
    "DeliveryResult",
    "DependencyError",
    "DriveItemInfo",
    "FileNotFound",
    "FileVersionInfo",
    "GraphRequestError",
    "IdempotencyCollision",
    "ItemChanged",
    "NameTaken",
    "OutputStoreError",
    "SharePointFileRef",
    "SharePointLockedError",
    "SharePointTarget",
    "StaleBaseConflict",
    "StromyAssetTransportError",
    "TargetNotAllowed",
    "UnsafePath",
    "WorkspaceStorageError",
    "cancel_upload_session",
    "class_outranks",
    "create_file_once",
    "deliver",
    "deliver_artifact",
    "PublishedArtifact",
    "artifact_blob_key",
    "mint_download_url",
    "publish_artifact",
    "deliver_to_sharepoint",
    "delete_item",
    "ensure_folder",
    "get_file_metadata",
    "list_children",
    "move_item",
    "list_file_versions",
    "push_to_url",
    "read_file",
    "tenant_key",
    "validate_upload_target",
    "__version__",
]
