"""Compatibility alias for the legacy FinPay implementation."""
import sys
from .legacy import detail_exports as _implementation
sys.modules[__name__] = _implementation
