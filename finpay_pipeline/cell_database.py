"""Compatibility alias for the cell-format implementation."""
import sys
from .cell_format import cell_database as _implementation
sys.modules[__name__] = _implementation
