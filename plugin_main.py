# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Adaptive Purge Tower"
# version = "0.1.1"
# description = "Adaptive-density purge tower that diverts toolchange flush into an on-bed tower."
# ///

"""OrcaSlicer 2.5+ slicing-pipeline plugin entrypoint.

All G-code logic lives in ``core/`` (pure Python, no ``orca`` imports) so it
can be unit-tested offline; only this module touches the ``orca`` API.
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

from core.config import ProcessSummary, TowerConfig
from core.dialects.bambu_ams import BambuAMSDialect
from core.dialects.base import FlushDialect
from core.gcode_parser import TowerPlacementError
from core.pipeline import transform_text

try:
    import orca
    _CAPABILITY_BASE = orca.slicing.SlicingPipelineCapabilityBase
    _PACKAGE_BASE = orca.base
    _PLUGIN_DECORATOR = orca.plugin
except (ImportError, AttributeError):
    class _StubStep:
        psGCodePostProcess = "psGCodePostProcess"

    class _StubSlicing:
        Step = _StubStep

    class _StubPluginResult:
        RecoverableError = "RecoverableError"
        FatalError = "FatalError"

    class _StubExecutionResult:
        @staticmethod
        def success(message: str = "", data: str = ""):
            return ("success", message, data)

        @staticmethod
        def failure(status, message: str, data: str = ""):
            return ("failure", status, message, data)

    class _StubOrca:
        slicing = _StubSlicing
        ExecutionResult = _StubExecutionResult
        PluginResult = _StubPluginResult
        base = object

        @staticmethod
        def plugin(cls):
            return cls

        @staticmethod
        def register_capability(cls):
            return cls

    orca = _StubOrca()  # type: ignore[assignment]
    _CAPABILITY_BASE = object
    _PACKAGE_BASE = object
    _PLUGIN_DECORATOR = orca.plugin

_LOG = logging.getLogger("adaptive_purge_tower")
DEFAULT_DIALECT: FlushDialect = BambuAMSDialect()
PLUGIN_NAME = "Adaptive Purge Tower"
ENCODING = "utf-8"


def _read_bed_size(ctx, config: TowerConfig) -> TowerConfig:
    """Override bed dimensions from the active preset bundle when present."""
    try:
        bundle = orca.host.preset_bundle()  # type: ignore[attr-defined]
        bed = getattr(bundle, "bed_size", None) or getattr(
            bundle, "printable_area", None
        )
        if bed is not None and len(bed) >= 2:
            config.bed_x = float(bed[0])
            config.bed_y = float(bed[1])
    except Exception:  # noqa: BLE001 - preset API is best-effort
        pass
    return config


def _write_atomic(path: str, text: str) -> None:
    directory = os.path.dirname(path) or "."
    fd, temp_path = tempfile.mkstemp(
        prefix=".apt_", suffix=".gcode", dir=directory
    )
    try:
        with os.fdopen(fd, "w", encoding=ENCODING, newline="\n") as handle:
            handle.write(text)
        os.replace(temp_path, path)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def _execution_failure(message: str):
    """Build a failure ExecutionResult, tolerating orca API variations."""
    failure = getattr(orca.ExecutionResult, "failure", None)
    if failure is not None:
        status = getattr(
            getattr(orca, "PluginResult", None), "RecoverableError", None
        )
        if status is None:
            status = getattr(
                getattr(orca, "PluginResult", None), "FatalError", message
            )
        try:
            return failure(status, message)
        except TypeError:
            try:
                return failure(message)
            except TypeError:
                pass
    error = getattr(orca.ExecutionResult, "error", None)
    if error is not None:
        return error(message)
    return orca.ExecutionResult.success(message)


def _summary_message(summary: ProcessSummary) -> str:
    if summary.mode == "object":
        mode_text = f"flush object '{summary.object_name}'"
    elif summary.mode == "box":
        mode_text = (
            f"{summary.width:.0f}x{summary.depth:.0f} mm tower at "
            f"({summary.tower_x:.1f},{summary.tower_y:.1f})"
        )
    else:
        mode_text = "no tower placed"
    message = (
        f"{PLUGIN_NAME}: {mode_text}; "
        f"{summary.swap_layers} swap layer(s), "
        f"{summary.total_diverted_mm3:.1f} mm3 diverted, "
        f"{summary.total_overflow_mm3:.1f} mm3 overflow"
    )
    if summary.recommendation:
        message += f"; {summary.recommendation}"
    return message


class AdaptivePurgeTower(_CAPABILITY_BASE):
    """Inserts an adaptive-density purge tower during G-code post-process."""

    def __init__(self, config: TowerConfig | None = None,
                 dialect: FlushDialect | None = None) -> None:
        super().__init__()
        self._config = config or TowerConfig()
        self._dialect = dialect or DEFAULT_DIALECT

    def get_name(self) -> str:
        return PLUGIN_NAME

    def execute(self, ctx):
        if ctx.step != orca.slicing.Step.psGCodePostProcess:
            return orca.ExecutionResult.success()
        gcode_path = ctx.gcode_path
        config = _read_bed_size(ctx, TowerConfig(**vars(self._config)))
        try:
            with open(gcode_path, encoding=ENCODING) as handle:
                original_text = handle.read()
            new_text, summary = transform_text(
                original_text, config, self._dialect
            )
            _write_atomic(gcode_path, new_text)
        except TowerPlacementError as error:
            _LOG.error("tower placement failed: %s", error)
            return _execution_failure(str(error))
        except Exception as error:  # noqa: BLE001 - report, never crash slicing
            _LOG.exception("adaptive purge tower failed")
            return _execution_failure(str(error))
        for warning in summary.warnings:
            _LOG.warning("%s", warning)
        message = _summary_message(summary)
        _LOG.info("%s", message)
        return orca.ExecutionResult.success(message)


def process_file(
    gcode_path: str,
    config: TowerConfig | None = None,
    dialect: FlushDialect | None = None,
) -> ProcessSummary:
    """Transform a G-code file in place; usable without OrcaSlicer."""
    active_config = config or TowerConfig()
    active_dialect = dialect or DEFAULT_DIALECT
    with open(gcode_path, encoding=ENCODING) as handle:
        original_text = handle.read()
    new_text, summary = transform_text(
        original_text, active_config, active_dialect
    )
    _write_atomic(gcode_path, new_text)
    return summary


@_PLUGIN_DECORATOR
class AdaptivePurgeTowerPackage(_PACKAGE_BASE):
    """Package class: registers this plugin's capabilities with OrcaSlicer."""

    def register_capabilities(self) -> None:
        orca.register_capability(AdaptivePurgeTower)
