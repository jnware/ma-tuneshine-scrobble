"""Errors raised while building artwork animations."""

from __future__ import annotations


class ArtworkCancelledError(Exception):
    """Artwork generation was abandoned before it finished."""
