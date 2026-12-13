# Cloud-phone portability

Start a new game without a HUD layout. Session IDs identify runs and never
select task rules in the Python player. The multi-device launcher enables
live target rechecks and unchanged-tap prevention with
`VISTA_RECHECK_TARGET=1`. Nearby alternating panel states produce a warning,
not a veto. Both checks work without OCR. Routine reminders keep a single
focus and its evidence. Full reviews and context recovery include the queue.

## Switching games

The multi-device launcher retains the existing deployment's two optional
readers through the default mapping
`VISTA_HUD_LAYOUTS=m2=legacy-m2,m3=legacy-m3`. Set `VISTA_HUD_LAYOUTS=` to
disable both, or list only the matching instances. For a direct CLI run,
`VISTA_HUD_LAYOUT` selects one layout and defaults to empty. A new game
should use a fresh instance name to isolate its guide, playbook and handoff.
If reusing a device name for a different game, clear its layout mapping
and start with separate game memory. These readers match specific 1280×720
screens. Generic mode does not recognize their prices, input bars or HP.

## Adding observations

Only add a reader if reliable telemetry is available. Register a
`HudLayout` in `src/vista/benchmarks/cloudphone/layouts.py`. The reader
takes encoded frame bytes and returns integer samples. Omit unreadable
values. Use stable lowercase keys such as `ore` or `rank_points`.
`auto`, `low_hp`, `input_bar` and `collapsed` are control flags.
The optional `progress_metrics` tuple lists (key, tolerance) pairs for
flat-progress detection during auto play. A layout guard can veto a risky
control. It cannot initiate a tap. Keep goals and routes in the game guide
or playbook, outside the execution loop.

## Review contract

* Use `[gain:ore] Collect ore` for a numeric outcome. A plain objective
  records a check and does not establish a gain.
* Continue an existing task with `[A1-2]`. Use `[after A1-1] [A1-2]` to add
  a prerequisite to that task without creating another task.
* Report `event 8 -> event 14 ore=12->19 source=quest` using actual values.
  Extra citations do not replace an explicit pair. A measurement needs
  positive change for the requested key. Cited HUD estimates can contradict
  a receipt or suggest a correction. Without a reader, the values are still
  model reports requiring visual review. No task is closed by OCR alone.
