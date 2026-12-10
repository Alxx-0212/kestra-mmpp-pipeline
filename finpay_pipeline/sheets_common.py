"""Compatibility alias for the legacy FinPay implementation."""
import sys
from .legacy import sheets_common as _implementation
sys.modules[__name__] = _implementation
