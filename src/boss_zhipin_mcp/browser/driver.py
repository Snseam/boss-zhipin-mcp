"""Unified browser driver helpers supporting Playwright (CDP/cloud) and Patchright (managed)."""

from __future__ import annotations

import importlib
import importlib.util
import sys

_ERROR_MODULES = (
    "playwright.async_api",
    "playwright._impl._errors",
    "patchright.async_api",
    "patchright._impl._errors",
)
_TIMEOUT_MODULES = ("playwright.async_api", "patchright.async_api")


def _collect_exception_types(modules, attr, *, import_missing=False):
    found = []
    for name in modules:
        mod = sys.modules.get(name)
        if mod is None and import_missing:
            try:
                mod = importlib.import_module(name)
            except ImportError:
                continue
        err = getattr(mod, attr, None)
        if (
            isinstance(err, type)
            and issubclass(err, BaseException)
            and err not in found
        ):
            found.append(err)
    return tuple(found)


def loaded_driver_errors() -> tuple[type[BaseException], ...]:
    """Return loaded Playwright/Patchright Error types without triggering imports."""
    return _collect_exception_types(_ERROR_MODULES, "Error", import_missing=False)


def driver_errors() -> tuple[type[BaseException], ...]:
    """Return installed Playwright and Patchright Error types."""
    return _collect_exception_types(_ERROR_MODULES, "Error", import_missing=True)


def timeout_errors() -> tuple[type[BaseException], ...]:
    """Return installed Playwright and Patchright TimeoutError types."""
    return _collect_exception_types(
        _TIMEOUT_MODULES, "TimeoutError", import_missing=True
    )


def has_driver_package(name: str) -> bool:
    """Check whether playwright or patchright async_api is importable without importing it."""
    try:
        return importlib.util.find_spec(f"{name}.async_api") is not None
    except (ImportError, ValueError):
        return False


def has_any_driver() -> bool:
    return has_driver_package("patchright") or has_driver_package("playwright")
