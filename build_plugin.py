"""Concatenates core/ + the entrypoint into one self-contained plugin file.

OrcaSlicer's "Install local plugin" copies a single .py file, so the
multi-module package cannot be imported at runtime.  This build script
inlines every internal module into ``adaptive_purge_tower.py`` (the file
the user points the installer at).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
MODULE_PATHS = (
    "core/config.py",
    "core/geometry.py",
    "core/gcode_parser.py",
    "core/dialects/base.py",
    "core/dialects/bambu_ams.py",
    "core/dialects/generic_mmu.py",
    "core/planner.py",
    "core/report.py",
    "core/emitter.py",
    "core/pipeline.py",
)
ENTRYPOINT_PATH = PROJECT_DIR / "plugin_main.py"
DIST_PATH = PROJECT_DIR / "adaptive_purge_tower.py"

PEP723_START = "# /// script"
PEP723_END = "# ///"
FUTURE_RE = re.compile(r"^from __future__ import")
INTERNAL_IMPORT_RE = re.compile(r"^(from\s+\.+|from\s+core\b|import\s+core\b)")
TOPLEVEL_IMPORT_RE = re.compile(r"^(import\s+\S+|from\s+\S+\s+import\s+.*)")
PAREN_OPEN_RE = re.compile(r"\([^)]*$")
SYS_PATH_RE = re.compile(r"(_PLUGIN_DIR|sys\.path)")


def _split_source(path: Path) -> tuple[list[str], set[str], list[str]]:
    """Return (pep723 header, stdlib imports, body) for one source file."""
    pep723: list[str] = []
    stdlib_imports: set[str] = set()
    body: list[str] = []
    in_pep723 = False
    skip_paren_block = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if in_pep723:
            pep723.append(line)
            if line.strip() == PEP723_END:
                in_pep723 = False
            continue
        if line.startswith(PEP723_START):
            in_pep723 = True
            pep723.append(line)
            continue
        if skip_paren_block:
            if ")" in line:
                skip_paren_block = False
            continue
        if FUTURE_RE.match(line):
            continue
        if INTERNAL_IMPORT_RE.match(line):
            if PAREN_OPEN_RE.search(line):
                skip_paren_block = True
            continue
        if TOPLEVEL_IMPORT_RE.match(line):
            stdlib_imports.add(line.strip())
            continue
        body.append(line)
    return pep723, stdlib_imports, body


def _clean_entrypoint_body(body: list[str]) -> list[str]:
    return [line for line in body if not SYS_PATH_RE.search(line)]


def build_text() -> str:
    """Concatenate the plugin sources and return the bundle text."""
    stdlib_imports: set[str] = set()
    pep723: list[str] = []
    module_bodies: list[tuple[str, list[str]]] = []
    for module_path in MODULE_PATHS:
        _pep, imports, body = _split_source(PROJECT_DIR / module_path)
        stdlib_imports.update(imports)
        module_bodies.append((module_path, body))
    pep723, imports, entrypoint_body = _split_source(ENTRYPOINT_PATH)
    stdlib_imports.update(imports)
    module_bodies.append(
        (ENTRYPOINT_PATH.name, _clean_entrypoint_body(entrypoint_body))
    )
    output: list[str] = list(pep723)
    output += ["", "from __future__ import annotations", ""]
    output += sorted(stdlib_imports)
    for module_name, body in module_bodies:
        while body and not body[0].strip():
            body.pop(0)
        while body and not body[-1].strip():
            body.pop()
        output += ["", "", f"# ==== {module_name} ====", ""]
        output += body
    output.append("")
    return "\n".join(output)


def build(path: Path = DIST_PATH) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(build_text(), encoding="utf-8")
    return path


if __name__ == "__main__":
    built_path = build()
    sys.stdout.write(f"wrote {built_path}\n")
