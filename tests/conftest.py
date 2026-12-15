"""Make integration submodules importable without loading Home Assistant."""

from __future__ import annotations

import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = ROOT / "custom_components" / "voltcraft_sem6000_spb012ble"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Namespace packages so submodule imports do not execute integration __init__.py
if "custom_components" not in sys.modules:
    cc = types.ModuleType("custom_components")
    cc.__path__ = [str(ROOT / "custom_components")]  # type: ignore[attr-defined]
    sys.modules["custom_components"] = cc

PKG = "custom_components.voltcraft_sem6000_spb012ble"
if PKG not in sys.modules:
    pkg = types.ModuleType(PKG)
    pkg.__path__ = [str(INTEGRATION)]  # type: ignore[attr-defined]
    sys.modules[PKG] = pkg
