# Ideas, concerns and mitigations

Notes from design discussions. Nothing here is committed to; items marked
"waiting for data" need real prints first.

## Ideas for the future

- **Flush into supports.** Orca can flush into supports; the plugin does not.
  May give little extra capacity for much work. Evaluate after looking at how
  much overflow real plates actually have.
- **Look-ahead density ramp.** The plugin knows every layer's demand ahead of
  time. Before a large jump in density, raise the preceding layers gradually.
  Measure the ramp in gap width: `gap(d) = line_width * (100 / d - 1)`, and
  limit how much the gap may shrink per layer to a number of nozzle widths.
  Layers needed = `ceil((gap_now - gap_target) / delta)`. For a 0.6 mm nozzle
  going 10% to 90%: about 3 layers at delta = 4 nozzles, 5 at 2, 10 at 1.
  Make delta a setting. Only upward steps need a ramp. Must handle
  drop-then-rise (for example 10% to 90% to 20% to 90%) and overlapping ramps.
- **Density diagnostics in the report.** List the largest layer-to-layer swings
  in total density and the gap under each. No change to printing behaviour, so
  it cannot increase chute flush. Build before the ramp.
- **Bridge-friendly printing on risky layers.** Where a dense layer sits on a
  sparse one, print the added infill slower with the fan on, with lines
  perpendicular to the layer below.
- **Density floor on `(infill)` objects.** For example 30 to 40 percent on
  layers that absorb nothing. Reduces the dynamic range and adds weight, at the
  cost of filament.
- **Gyroid or other infill patterns.** The plugin writes its own rectilinear
  lines. Another pattern would need a generator of its own. Unproven that it
  helps with density transitions.
- **Per-object maximum density** beyond the two global caps, and a per-object
  `(infill)`-style override for thin or delicate features.
- **Expose settings in the OrcaSlicer UI** via the plugin's Config tab (JSON per
  capability) instead of editing `TowerConfig` defaults.
- **Per-swap chute risk listing** in the report: remaining chute volume per swap
  event, since any chute flush can cause a clog and more adds more risk.
- **Generic multi-extruder dialect:** subtract what Orca's prime tower already
  absorbs from the configured purge volume, using a real non-Bambu G-code.
- **Better recommendation sizing.** Account for a new object's own infill when
  it is not empty, and take colour-pattern boundary layers into account.
  - **Tight height, not rounded.** The recommended height is rounded up to the
    next 5 mm. A real report said `23 x 23 x 15 mm` when the last layer that
    needed capacity was Z = 11.34, so `23 x 23 x 11.34 mm` removes the same
    waste. Report the exact height of the highest layer the object must reach
    (optionally rounded up to the next layer, not to 5 mm).
  - **Skin layers, today.** The same report sized the object for Z = 0.54, a
    layer where the existing objects have zero capacity because they are
    printing bottom skin. The plugin currently only adds infill on top of what
    a layer already prints, so a new object has no room at its own bottom and
    top skin layers either (see the next two items).
  - **Why does Orca leave flush at skin layers? (investigate first.)** Order
    of events: Orca does all of its own flushing first. For each swap it marks
    whole infill blocks of objects with "Flush into this object" (the `(flush)`
    objects) and prints them with the incoming filament, subtracting each
    block's volume from the flush owed (`WipingExtrusions` in Orca's source).
    Whatever it could not place stays in the G-code as chute flush. The plugin
    only sees that remainder and adds extra lines to the marked objects. With
    the option on, every infill role is eligible in Orca, including top and
    bottom skin (`is_overriddable`). Yet 100 mm3 was left at Z = 0.54, where
    the plugin finds zero capacity. Not yet known why Orca left it (candidates:
    extruder-order rules on that layer, blocks too small, first-layer
    handling). Find out before designing anything. Do not reimplement Orca's
    reordering in post-processing.
    Mixed colours on the bottom and top faces of skin used this way would be
    visible on `(infill)` products.
  - **Sizing should know skin exists.** Until the item above is understood,
    exclude layers where capacity is zero because of skin from the sizing and
    report their leftover separately.
- **Optimise for ROI, not only waste.** Cost model covers material, machine
  time, labour (setup, cleanup, clog recovery) and the value of heavier or
  higher-quality product. Compare chute versus plate time on real plates.

## Concerns and mitigations

| Concern | Status | Mitigation |
|---|---|---|
| Dense layer sags over a sparse layer below | Probably smaller than feared: bridge span is the gap below, about 4 mm at 15% on a 0.6 mm nozzle. Spreading flush over many objects shrinks per-object jumps. Waiting for data. | Diagnostics, slower or fan-on printing on risky layers, look-ahead ramp. |
| Constant sparse/dense flip-flop between layers | Measured added volume alternates about 1.5x between layers (flush matrix 100 vs 150 mm3), not 10% vs 90%. Waiting for data. | Same as above. |
| Over-extrusion: extra infill printed on top of an object's own infill | Found and fixed. Capacity is now interior volume times the cap minus the infill already on that layer, so skin layers get about zero. | Done. |
| Colour show-through on thin walls or translucent filament | Minor if already flushing into that infill. Test on thin and light models. | Keep infill inside the inner wall (with inset); use opaque filaments; `(infill)` is opt in. |
| Heat build-up from dense layers | More material per layer means more time per layer, so minimum-layer-time and fans get more cooling. Watch small objects when many are dense at once. | Even split across objects; per-object density caps. |
| Articulated joints and tight tolerances | Joints are normally printed at high density already. | `(infill)` marker makes touching real models opt in; per-object caps. |
| Very large flush on one layer (several swaps stacked) | Seen on a layer where the last two-colour layer needs two swaps. The leftover on such layers is a boundary effect. | Report lists the top overflow layers. Adding capacity sized for one layer is rarely worth it. |
| Objects with no walls found on a layer | Treated as zero capacity; flush stays in the chute. | Report shows where. |
| Orca's own object labels for real models (overhang walls, bridges) | Overhang walls handled; real dragon models not yet run through it. | Test with real articulated models. |
| Absorbing flush in sacrificial objects does not save filament | True. Benefit is avoiding clogs, time and cleanup. Real products absorbing flush saves filament. | Prefer `(infill)` on real products; use `(flush)` objects for the remainder. |
