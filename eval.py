"""Root-level short alias for :mod:`domain.evaluation`."""
from domain.evaluation import *  # noqa: F401,F403
from domain import evaluation as _implementation

__all__ = [name for name in dir(_implementation) if not name.startswith("_")]
