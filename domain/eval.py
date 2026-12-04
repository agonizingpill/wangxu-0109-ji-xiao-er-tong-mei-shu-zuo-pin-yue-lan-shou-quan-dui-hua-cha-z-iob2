"""Compatibility alias for :mod:`domain.evaluation`.

The evaluation workflow lives in ``domain.evaluation`` next to ``retrieval``;
this module keeps ``domain.eval`` importable as a short alias.
"""
from domain.evaluation import *  # noqa: F401,F403
from domain import evaluation as _implementation

__all__ = [name for name in dir(_implementation) if not name.startswith("_")]
