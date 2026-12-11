"""Structural extraction contracts owned by Mortis Engine; these do not authorize source access.

The App keeps this import path. Change the contracts and EXTRACTOR_VERSION in
`mortis_engine/code_graph/contracts.py`, then release the engine.
"""

from mortis_engine.code_graph.contracts import (
    EXTRACTION_SECONDS,
    EXTRACTOR_VERSION,
    MAX_FACTS,
    MAX_FILE_BYTES,
    MAX_FILES,
    MAX_INDEXED_FILE_BYTES,
    MAX_INDEXED_FILES,
    MAX_INDEXED_SOURCE_BYTES,
    MAX_REQUEST_BYTES,
    MAX_RESULT_BYTES,
    MAX_SOURCE_BYTES,
    MAX_TREE_ENTRIES,
    CodeGraphFile,
    CodeGraphImport,
    CodeGraphLimits,
    CodeGraphLocation,
    CodeGraphRequest,
    CodeGraphResult,
    CodeGraphSource,
    CodeGraphSymbol,
    Digest,
    FileStatus,
    GitSha,
    GraphText,
    ParseDiagnostic,
    RepositoryPath,
    StrictModel,
    blob_sha,
    repository_path,
    source_lines,
    stored_text,
)
from pydantic import Field

__all__ = [
    "EXTRACTION_SECONDS", "EXTRACTOR_VERSION", "MAX_FACTS", "MAX_FILE_BYTES", "MAX_FILES", "MAX_INDEXED_FILE_BYTES",
    "MAX_INDEXED_FILES", "MAX_INDEXED_SOURCE_BYTES", "MAX_REQUEST_BYTES", "MAX_RESULT_BYTES", "MAX_SOURCE_BYTES",
    "MAX_TREE_ENTRIES", "CodeGraphFile", "CodeGraphImport", "CodeGraphLimits", "CodeGraphLocation", "CodeGraphRequest",
    "CodeGraphResult", "CodeGraphSource", "CodeGraphSymbol", "Digest", "FileStatus", "GitSha", "GraphFailure",
    "GraphText", "ParseDiagnostic", "RepositoryPath", "StrictModel", "blob_sha", "repository_path", "source_lines",
    "stored_text",
]


class GraphFailure(StrictModel):
    # Saved with a snapshot. The App owns this model, because the Engine does not use it.
    code: str
    stage: str
    message: str
    recovery: str
    measurements: dict[str, int] = Field(default_factory=dict)
    attempt_reference: str | None = None
