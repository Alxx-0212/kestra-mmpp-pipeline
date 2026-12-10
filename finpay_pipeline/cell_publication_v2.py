"""Compatibility alias for the cell-format implementation."""
import sys
from .cell_format import cell_publication_v2 as _implementation
sys.modules[__name__] = _implementation
