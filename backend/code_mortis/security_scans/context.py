"""Bounded source navigation for security scans. Mortis Engine owns the implementation."""

from mortis_engine.review.errors import ReviewStopped as EngineReviewStopped
from mortis_engine.security_scans import context as native
from mortis_engine.security_scans.context import (
    MAX_BYTES,
    MAX_FILE_BYTES,
    MAX_FILES,
    MAX_HINT_BYTES,
    MAX_HINT_PATHS,
    MAX_HINTS,
    MAX_NAME_BYTES,
    MAX_REFERENCES,
    MAX_SYMBOLS,
    VERSION,
)

from code_mortis.core.errors import ReviewStopped

__all__ = ["MAX_BYTES", "MAX_FILE_BYTES", "MAX_FILES", "MAX_HINT_BYTES", "MAX_HINT_PATHS", "MAX_HINTS", "MAX_NAME_BYTES",
           "MAX_REFERENCES", "MAX_SYMBOLS", "VERSION", "source_navigation"]


def source_navigation(item, sources, available_paths, stopped):
    try:
        return native.source_navigation(item, sources, available_paths, stopped)
    except EngineReviewStopped as exc:
        # App callers handle the App cancellation error.
        raise ReviewStopped(str(exc)) from exc
