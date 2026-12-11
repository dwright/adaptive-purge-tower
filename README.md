# Adaptive Purge Tower

An OrcaSlicer 2.5+ slicing-pipeline plugin that sends filament-change flush into
objects on your plate instead of down the printer's waste chute.

Status: 0.1.0 (pre-1.0, experimental). It has been tested offline (pytest)
and on a handful of real OrcaSlicer 2.5.3 slices for a Bambu Lab A1 with an AMS. It has not yet
been validated by printing real production plates. Review the Preview tab
before you print anything.

## Why use it

Every filament change on a multi-colour print flushes old colour out of the
nozzle. By default that material goes into a chute or a prime tower. That has
costs:

- **Chute clogs.** On a Bambu A1 the flushed filament can clog the chute. The
  printer detects it and pauses, which costs print time and your attention.
  Any material that goes down the chute adds risk, and more of it adds more.
- **Time.** Flushing to the chute is slow: several pulses, with pauses and
  wipes between them. Printing the same material onto the plate is faster.
- **Cleanup.** Flush on the plate ends up inside things you were printing
  anyway, rather than in a bin.

The plugin lets you pick which objects absorb the flush. It raises the infill
density of just those objects, only on layers that need it, by exactly the
amount of material that would have gone down the chute. If you flush into the
infill of real products, the material is not discarded at all. Layers that
need no flush are left alone.

## What it does

1. Runs after OrcaSlicer generates G-code (the `psGCodePostProcess` step).
2. Reads how much filament each swap would flush (the `; FLUSH_START` to
   `; FLUSH_END` blocks in Bambu filament-change G-code).
3. Finds your marked objects by name (see below) and rebuilds each layer's
   interior from that object's wall toolpaths.
4. Works out how much each object can absorb on that layer: interior volume up
   to a density cap, minus the infill the object already prints.
5. Splits the flush across all marked objects in proportion to capacity, so
   every object ends up at the same added density.
6. Removes that amount from the chute flush and prints it as extra rectilinear
   infill inside the objects, at the correct Z, with retraction and the
   printer's own lift restored afterwards.
7. Writes a report into the G-code header showing how much was moved, how much
   is left in the chute, and how big an extra object would need to be to move
   the rest.

It never changes cut, retract, load or wipe moves, and it never touches
objects whose names are not marked.

## Marking objects

Rename objects in OrcaSlicer's Objects list:

| Name contains | Meaning |
|---|---|
| `(flush)` | Dedicated flush object. Used up to `max_infill_pct`. |
| `(infill)` | A real product you allow the plugin to densify. Used up to `max_model_infill_pct`. |
| neither | Never modified. |

Matching is case-insensitive. Use as many marked objects as you like, including
multiple copies of the same object.

If no object is marked, the plugin falls back to printing a small auto-placed
tower (default 30 x 30 mm) in free space on the bed. If there is no room, it
leaves the G-code unchanged and tells you why.

## Installing

1. Download `adaptive_purge_tower.py` from the [latest GitHub release](
   https://github.com/dwright/adaptive-purge-tower/releases), or use the
   file in this repository's root (built from source with
   `python build_plugin.py`). It is a generated bundle of everything under
   `core/` and has no other dependencies.
2. In OrcaSlicer 2.5+, open **File > Plugins > Install local plugin** and
   choose that file.
3. Make sure the plugin is activated in the Plugins window.
4. In your process preset go to **Others** (Advanced mode, scroll to the
   bottom), find **Slicing Pipeline Plugin**, and select **Adaptive Purge
   Tower**. Save the preset.
5. Quit and reopen OrcaSlicer after installing or updating the plugin. A
   refresh does not reload code that is already loaded.

## Using it

1. Keep **Label objects** turned on (Process > Others > G-code output). The
   plugin finds objects through the `; printing object ...` labels.
2. Rename the objects you want to absorb flush with `(flush)` or `(infill)`.
3. Slice and export. Check the Preview tab, especially the marked objects'
   infill, before you print.
4. Open the exported G-code and read the `Adaptive Purge Tower report` near the
   top.

Example report:

```
; ===== Adaptive Purge Tower report =====
; flush demand:        9922.3 mm3 (~12.5 g filament)
; diverted:            9771.3 mm3 (~12.3 g filament)
; remaining in chute:  151.1 mm3
; chute waste removed: 98.5%
; swap layers:         78 (1 with chute overflow)
; overflow layers:       1
;   Z=11.34: demand 326.3 mm3, capacity 175.2 mm3, short 151.1 mm3
; Cube (flush) id:1 copy:0 [flush]: 8977.1 mm3 absorbed (avg 88% of capacity)
; recommendation: Add an additional rectangular object ...
; ===== end report =====
```

Orca's own prime tower is a different thing: it keeps the nozzle pressure
primed and is not affected by this plugin. Leave it enabled if you need it.

## Settings

Defaults live in `core/config.py` (`TowerConfig`). They are not yet exposed in
OrcaSlicer's UI. To change one, edit the default, rebuild, and reinstall (see
Development). The ones you are most likely to want:

- `max_infill_pct` (95): cap on total density for `(flush)` objects
- `max_model_infill_pct` (95): cap for `(infill)` objects
- `min_infill_pct`, `wall_count`, `line_width`, `max_volumetric_speed`
- `width` and `depth` (30 mm): size of the auto tower used when nothing is marked

## Known limits

- Tested against Bambu A1 / AMS output. The generic `T<n>` multi-extruder path
  exists but has not been tested against a real non-Bambu G-code.
- Added infill is rectilinear. Large jumps in density between layers may need a
  look-ahead ramp (see `IDEAS.md`); this has not been validated by a real print.
- The plugin makes no attempt to flush into supports.
- A layer with several swaps stacked in it can need more flush than your
  objects can hold, and the remainder still goes down the chute. The report
  lists those layers.

## Development

```
cd adaptive_purge_tower
uv venv --python 3.12 .venv && uv pip install pytest
.venv/bin/python -m pytest tests -q
.venv/bin/python build_plugin.py   # regenerates adaptive_purge_tower.py
```

The G-code logic is pure Python under `core/` and has no dependency on the
`orca` module, so it can be tested without OrcaSlicer. `plugin_main.py` is the
only file that touches `orca`. `adaptive_purge_tower.py` at the repository root
is generated by `build_plugin.py`; do not edit it directly.

OrcaSlicer only copies one file when it installs a local plugin, which is why a
single-file bundle is generated.

## License

MIT. See `LICENSE`.
