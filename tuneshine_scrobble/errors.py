"""Errors raised while preparing artwork for a Tuneshine display."""

from __future__ import annotations


class ArtworkCancelledError(Exception):
    """Artwork generation was abandoned before it finished."""
