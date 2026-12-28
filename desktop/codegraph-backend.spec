# PyInstaller recipe for the backend; run it through prepare-backend.sh.
import os

from PyInstaller.utils.hooks import collect_submodules, copy_metadata

source = os.environ["CODEGRAPH_SOURCE"]


def shipped(name):
    # mcp.cli needs typer, which is not installed.
    return not name.startswith(("mcp.cli", "langsmith.cli")) and ".tests" not in name


# These packages load parts of themselves by name, which analysis cannot see.
hidden_imports = [
    module
    for package in (
        "app",
        "langchain_anthropic",
        "langchain_core",
        "langgraph",
        "mcp",
        "mcp_types",
        "neo4j",
        "tiktoken_ext",
        "uvicorn",
    )
    # Some packages have optional parts whose own dependencies are not installed.
    for module in collect_submodules(package, filter=shipped, on_error="ignore")
]
assert "app.main" in hidden_imports
metadata = [
    entry
    for package in ("langchain-anthropic", "langchain-core", "langgraph", "mcp", "neo4j")
    for entry in copy_metadata(package)
]

analysis = Analysis(
    [os.path.join(source, "desktop_main.py")],
    pathex=[source],
    datas=metadata,
    hiddenimports=hidden_imports,
    excludes=["tkinter", "setuptools", "readline", "curses"],
)
pyz = PYZ(analysis.pure)
options = dict(exclude_binaries=True, console=True, target_arch="arm64", upx=False)
backend = EXE(pyz, analysis.scripts, name="codegraph-backend", **options)
# The same frozen files with another entry point, to test them. Not collected.
check = EXE(
    pyz,
    analysis.scripts[:-1],
    [("check_backend", os.path.join(SPECPATH, "check_backend.py"), "PYSOURCE")],
    name="codegraph-check",
    **options,
)
COLLECT(backend, analysis.binaries, analysis.datas, name="backend", upx=False)
