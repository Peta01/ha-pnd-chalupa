"""Načte pnd.py a storage.py bez __init__.py integrace (ten potřebuje Home Assistant)."""
import importlib
import sys
import types
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "pnd_chalupa"
if "pndpkg" not in sys.modules:
    pkg = types.ModuleType("pndpkg")
    pkg.__path__ = [str(PKG_DIR)]
    sys.modules["pndpkg"] = pkg
pnd = importlib.import_module("pndpkg.pnd")
storage = importlib.import_module("pndpkg.storage")
tariff = importlib.import_module("pndpkg.tariff")
