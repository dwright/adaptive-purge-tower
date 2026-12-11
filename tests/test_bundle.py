import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
FIXTURE = PROJECT_DIR / "tests" / "fixtures" / "bambu_ams_minimal.gcode"


def test_bundled_plugin_runs_standalone(tmp_path):
    sys.path.insert(0, str(PROJECT_DIR))
    import build_plugin

    dist_path = build_plugin.build()
    work_dir = tmp_path / "isolated"
    work_dir.mkdir()
    plugin_copy = work_dir / "adaptive_purge_tower.py"
    gcode_copy = work_dir / "input.gcode"
    shutil.copy(dist_path, plugin_copy)
    shutil.copy(FIXTURE, gcode_copy)
    driver = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('apt', {str(plugin_copy)!r})\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "sys.modules[spec.name] = module\n"
        "spec.loader.exec_module(module)\n"
        f"summary = module.process_file({str(gcode_copy)!r})\n"
        "assert summary.swap_layers == 1\n"
        "assert summary.total_diverted_mm3 > 0\n"
        "assert module.AdaptivePurgeTower().get_name() == 'Adaptive Purge Tower'\n"
        "text = open(sys.argv[1]).read()\n"
        "assert '; FEATURE: Adaptive Purge Tower' in text\n"
        "assert 'M620 S1' in text\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", driver, str(gcode_copy)],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
    )
    assert result.returncode == 0, result.stderr
