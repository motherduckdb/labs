"""Fallback purchasing terms shared by every layer that prices a buy.

A SKU whose quote and supplier record both lack a minimum order still has to
be bought in lots of something. Release, the OTB router, and the forward
deposit-need estimate must all assume the same something, or a request sized
under one number gets charged under another.
"""

from __future__ import annotations

# Minimum order quantity assumed when neither sku_supplier_terms nor the
# supplier record carries one.
DEFAULT_MOQ_UNITS = 500

__all__ = ["DEFAULT_MOQ_UNITS"]
