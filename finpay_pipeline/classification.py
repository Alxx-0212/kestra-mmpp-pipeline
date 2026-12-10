"""Compatibility alias for the legacy FinPay implementation."""
import sys
from .legacy import classification as _implementation
sys.modules[__name__] = _implementation
