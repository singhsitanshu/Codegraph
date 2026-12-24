"""Language adapters. Each module exposes ``ADAPTER``; add new ones to the registry."""

from __future__ import annotations

from importlib import import_module

from app.guardrails.model import LanguageAdapter

_MODULES = ("python", "golang", "javascript", "java")


def load_adapters() -> tuple[LanguageAdapter, ...]:
    return tuple(
        import_module(f"{__name__}.{module}").ADAPTER for module in _MODULES
    )
