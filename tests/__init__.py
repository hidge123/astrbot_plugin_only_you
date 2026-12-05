"""Offline unittest package for the OnlyYou plugin (stdlib only, no pytest required)."""

import os as _os
import sys as _sys
import types as _types

_PROJECT_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if "OnlyYou" not in _sys.modules:
    _pkg = _types.ModuleType("OnlyYou")
    _pkg.__path__ = [_PROJECT_ROOT]
    _pkg.__package__ = "OnlyYou"
    _sys.modules["OnlyYou"] = _pkg
