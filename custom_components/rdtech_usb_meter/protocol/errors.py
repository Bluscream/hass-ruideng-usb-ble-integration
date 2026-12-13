"""Exceptions raised by the RDTech protocol and transport layers."""

from __future__ import annotations


class RdTechError(Exception):
    """Base class for every error raised by this package."""


class FrameError(RdTechError):
    """A received frame is incomplete, corrupted or not from a supported meter."""


class TransportError(RdTechError):
    """The connection to the meter failed or timed out."""
