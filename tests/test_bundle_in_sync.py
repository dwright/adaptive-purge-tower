"""The committed bundle must match what build_plugin.py generates."""

import importlib.util
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
BUNDLE_PATH = PROJECT_DIR / "adaptive_purge_tower.py"


def _load_build_plugin():
    spec = importlib.util.spec_from_file_location(
        "build_plugin", PROJECT_DIR / "build_plugin.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_committed_bundle_matches_build():
    build_plugin = _load_build_plugin()
    generated = build_plugin.build_text()
    committed = BUNDLE_PATH.read_text(encoding="utf-8")
    assert generated == committed, (
        "adaptive_purge_tower.py is out of date; "
        "run `.venv/bin/python build_plugin.py` to regenerate it"
    )
