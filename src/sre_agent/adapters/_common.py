"""Compatibility re-export for the read adapters.

The text-bounding helper lives in tools.py. This module re-exports it
so existing imports from sre_agent.adapters._common keep working.
"""

from __future__ import annotations

from ..tools import _bound

__all__ = ["_bound"]
