"""Root-level compatibility shim for the paired weight evaluation engine.

The implementation is :mod:`domain.evaluation`; this shim allows callers that
import the workflow as a top-level module to use the same API.
"""
from domain.evaluation import *  # noqa: F401,F403
from domain import evaluation as _implementation

__all__ = [name for name in dir(_implementation) if not name.startswith("_")]
