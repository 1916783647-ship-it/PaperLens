"""Reusable PDF preparation; no UI or model API dependency."""

from .models import PaperBundle
from .parser import ParseConfig, ParseError, parse_paper

__all__ = ["PaperBundle", "ParseConfig", "ParseError", "parse_paper"]
__version__ = "0.6.0"
