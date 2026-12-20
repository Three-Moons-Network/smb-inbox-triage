"""
Make ``from src.xxx import ...`` work inside the deployed package.

The deployed package holds the *contents* of ``src/``, so ``classifier/``, ``adapters/``
and the rest sit at the top level and there is no ``src`` package. Simply adding one is
not enough: Python would load ``classifier.models`` and ``src.classifier.models`` as two
modules with two different ``EmailMessage`` classes, and Pydantic rejects an instance of
one where it expects the other. Each module is therefore loaded once and registered
under both names.
"""

from __future__ import annotations

import importlib
import os
import sys
import types


def register(*names: str) -> None:
    """
    Import each module and register it as ``src.<name>`` too.

    Order matters: list a module after its package and after the modules it imports.
    """
    if "src" not in sys.modules:
        package = types.ModuleType("src")
        package.__path__ = [os.path.dirname(os.path.abspath(__file__))]
        package.__package__ = "src"
        sys.modules["src"] = package

    for name in names:
        sys.modules[f"src.{name}"] = importlib.import_module(name)
