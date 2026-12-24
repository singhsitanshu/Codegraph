"""Import rules that every backend module obeys, including ones added later.

Code is grouped by feature, so each feature package mixes Neo4j query modules
with the application code and routes that use them. The rules below are
allow-lists: a new module may not open the database, import FastAPI, or be
used by persistence code until it is deliberately listed here.
"""

import ast
import os
import subprocess
import sys
from collections.abc import Callable
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

import pytest


BACKEND_ROOT = Path(__file__).resolve().parents[1]

PERSISTENCE_MODULES = {
    "app.database.driver",
    "app.database.errors",
    "app.graph.schema",
    "app.graph.writer",
    "app.graph.queries",
    "app.communities.clustering",
    "app.communities.store",
    "app.agent.code_queries",
}
"""The only modules that may open the driver or import neo4j."""

FOUNDATION_MODULES = {
    "app.config",
    "app.database.driver",
    "app.database.errors",
    "app.embeddings.constants",
    "app.graph.repository_lock",
    "app.repositories.names",
}
"""All that persistence modules, and these modules themselves, may import."""

HTTP_MODULES = {"app.main", "app.http_errors", "app.webhooks.signature"}
"""Modules that may import FastAPI, besides each feature's ``routes``."""

Imports = dict[str, set[str]]
"""Dotted names imported by each module, such as ``app.config.settings``."""


def _imported_names(source: str, package: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            origin = resolve_name("." * node.level + (node.module or ""), package)
            names.update(f"{origin}.{alias.name}" for alias in node.names)
    return names


def _read_app_imports() -> Imports:
    imports: Imports = {}
    for path in (BACKEND_ROOT / "app").rglob("*.py"):
        package = ".".join(path.parent.relative_to(BACKEND_ROOT).parts)
        module = package if path.stem == "__init__" else f"{package}.{path.stem}"
        imports[module] = _imported_names(path.read_text(encoding="utf-8"), package)
    return imports


def _is_within(name: str, module: str) -> bool:
    return name == module or name.startswith(f"{module}.")


def _app_dependencies(imports: Imports, module: str) -> set[str]:
    """Resolve the names ``module`` imports to the app modules defining them."""

    return {
        max((known for known in imports if _is_within(name, known)), key=len)
        for name in imports[module]
        if _is_within(name, "app")
    }


def _persistence_violations(imports: Imports) -> set[str]:
    return {
        f"{module} imports {dependency}"
        for module in PERSISTENCE_MODULES | FOUNDATION_MODULES
        for dependency in _app_dependencies(imports, module) - FOUNDATION_MODULES
    }


def _entrypoint_violations(imports: Imports) -> set[str]:
    return {
        f"{module} imports app.main"
        for module in imports
        if "app.main" in _app_dependencies(imports, module)
    }


def _fastapi_violations(imports: Imports) -> set[str]:
    return {
        f"{module} imports {name}"
        for module, names in imports.items()
        if module not in HTTP_MODULES and not module.endswith(".routes")
        for name in names
        if _is_within(name, "fastapi") or _is_within(name, "starlette")
    }


def _driver_violations(imports: Imports) -> set[str]:
    return {
        f"{module} imports {name}"
        for module, names in imports.items()
        if module not in PERSISTENCE_MODULES
        for name in names
        if _is_within(name, "app.database.driver") or _is_within(name, "neo4j")
        if (module, name) != ("app.main", "app.database.driver.close_neo4j_driver")
    }


def _package_violations(imports: Imports) -> set[str]:
    """Report packages whose ``__init__`` would load modules behind an import."""

    return {
        f"{module} imports {name}"
        for module, names in imports.items()
        if any(other.startswith(f"{module}.") for other in imports)
        for name in names
    }


def _cycle_violations(imports: Imports) -> set[str]:
    graph = {module: _app_dependencies(imports, module) for module in imports}
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        return {" imports ".join(reversed(exc.args[1]))}
    return set()


@pytest.mark.parametrize(
    "find_violations",
    [
        _persistence_violations,
        _entrypoint_violations,
        _fastapi_violations,
        _driver_violations,
        _package_violations,
        _cycle_violations,
    ],
)
def test_app_obeys_import_rule(find_violations: Callable[[Imports], set[str]]) -> None:
    assert find_violations(_read_app_imports()) == set()


@pytest.mark.parametrize(
    ("find_violations", "module", "source", "violation"),
    [
        (
            _persistence_violations,
            "app.graph.writer",
            "from app.billing import invoices",
            "app.graph.writer imports app.billing.invoices",
        ),
        (
            _persistence_violations,
            "app.graph.queries",
            "def f():\n    from . import view",
            "app.graph.queries imports app.graph.view",
        ),
        (
            _persistence_violations,
            "app.repositories.names",
            "import app.parsing.parser",
            "app.repositories.names imports app.parsing.parser",
        ),
        (
            _entrypoint_violations,
            "app.billing.jobs",
            "from app.main import app",
            "app.billing.jobs imports app.main",
        ),
        (
            _entrypoint_violations,
            "app.billing.jobs",
            "from app import main",
            "app.billing.jobs imports app.main",
        ),
        (
            _fastapi_violations,
            "app.billing.jobs",
            "from fastapi import HTTPException",
            "app.billing.jobs imports fastapi.HTTPException",
        ),
        (
            _fastapi_violations,
            "app.graph.writer",
            "import starlette.status",
            "app.graph.writer imports starlette.status",
        ),
        (
            _driver_violations,
            "app.billing.jobs",
            "from app.database.driver import get_neo4j_driver",
            "app.billing.jobs imports app.database.driver.get_neo4j_driver",
        ),
        (
            _driver_violations,
            "app.billing.jobs",
            "from app.database import driver",
            "app.billing.jobs imports app.database.driver",
        ),
        (
            _driver_violations,
            "app.billing.jobs",
            "from neo4j import AsyncGraphDatabase",
            "app.billing.jobs imports neo4j.AsyncGraphDatabase",
        ),
        (
            _driver_violations,
            "app.main",
            "from app.database.driver import get_neo4j_driver",
            "app.main imports app.database.driver.get_neo4j_driver",
        ),
        (
            _package_violations,
            "app.billing",
            "from app.billing.invoices import Invoice",
            "app.billing imports app.billing.invoices.Invoice",
        ),
    ],
)
def test_import_rule_rejects_violation(
    find_violations: Callable[[Imports], set[str]],
    module: str,
    source: str,
    violation: str,
) -> None:
    imports = _read_app_imports() | {"app.billing": set(), "app.billing.invoices": set()}
    assert violation not in find_violations(imports)

    imports[module] = _imported_names(source, package=module.rpartition(".")[0])

    assert violation in find_violations(imports)


def test_cycle_rule_rejects_cycle() -> None:
    imports = {
        "app": set(),
        "app.a": _imported_names("from app import b", "app"),
        "app.b": _imported_names("def f():\n    from app.a import helper", "app"),
    }

    (cycle,) = _cycle_violations(imports)

    assert "app.a imports app.b" in cycle
    assert "app.b imports app.a" in cycle


def _import_without_database(module: str, root: Path) -> subprocess.CompletedProcess[str]:
    """Import ``module`` in a fresh interpreter where opening a driver fails."""

    script = f"""
from unittest.mock import patch
error = AssertionError("opened a driver on import")
with (
    patch("neo4j.AsyncGraphDatabase.driver", side_effect=error),
    patch("neo4j.GraphDatabase.driver", side_effect=error),
):
    import {module}
"""
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=root,
        env={**os.environ, "NEO4J_URI": "bolt://localhost:1"},
        capture_output=True,
        text=True,
    )


def test_importing_the_entrypoint_opens_no_database_connection() -> None:
    result = _import_without_database("app.main", BACKEND_ROOT)

    assert result.returncode == 0, result.stderr


def test_import_check_rejects_a_module_that_opens_a_driver(tmp_path: Path) -> None:
    (tmp_path / "eager.py").write_text(
        "import neo4j\nneo4j.AsyncGraphDatabase.driver('bolt://localhost:1')\n",
        encoding="utf-8",
    )

    result = _import_without_database("eager", tmp_path)

    assert "opened a driver on import" in result.stderr
