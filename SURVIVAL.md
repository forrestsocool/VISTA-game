# Cloud-phone survival checks

The default is off. Never set the watcher's environment in the model sandbox.
The existing launcher isolates VISTA_MEMORY_DIR per player. The application and
auditor must receive the same value. Existing layout checks still apply.

## Offline evaluation

Run with PYTHONPATH=src. Supply a reference screenshot and the full track rectangle
in screenshot pixels, even if the bar is only partly filled. The values below
describe an example fixture. No game coordinates are bundled with the player.

```sh
python -m vista.benchmarks.cloudphone.survival_replay full.png frame*.png \
    --hp 100 --bar 20 10 200 12 --output gauges.json
```

The output file is created exclusively. Without --output the command writes
only JSON lines to stdout. For vertical or reversed bars set --direction to up,
down or left. For evenly spaced frames only, --interval sets the spacing in
seconds and enables trend estimation. For legible numeric HP, optional --digits
takes x, y, width, height and the verified denominator. OCR uses a local Tesseract
executable. Treat unknown, conflicting, or occluded images as unverified.
Recalibrate after layout or character changes. The live monitor can also
update maximum HP in memory after three separate OCR samples within 90 s
agree with visible fill of at least 60%. Validate low, full,
overlay, death and revival frames independently.

## Observation and enforcement

* VISTA_SURVIVAL=shadow reads gauges.json in the player's memory directory.
  Seed it with a reviewed calibration first. The monitor samples native video
  through the existing browser worker. It does not publish actions, model tools,
  agenda items or audit prompts. Read survival.jsonl in the run directory.
  If no decoded video or calibration is available there are no live readings.
* VISTA_SURVIVAL=guard enables report_survival and the short-wait policy. Report
  the current event, zone, safe flag and visible values. Use activity=market for
  the search reminder. Distinguish paid runs, free bosses and field deaths with
  encounter. Mark temporary bonuses with buffed=true. Survival reports and
  confirmed calibration live outside GUIDE in survival.sqlite3 and gauges.json.
  Avoidance is strategic advice. A zone is not inferred from a tap. The monitor
  cannot block arbitrary dungeon navigation. Policies do not grant spending
  authority. Use the existing user directives and PLAYBOOK for purchases.
* In guard mode each screen action requires a top-level hp pair [current,max]
  from the displayed player HUD, or null when unreadable. Batched taps use
  one pair for the whole decision. Memory tools and the auditor are unchanged.
  The host checks this before sending input. Below 45%, ordinary actions
  are skipped and waits capped at 2 seconds. Loss of the HUD cannot by
  itself clear danger. Two healthy reports or fresh stable video with no
  contrary report can clear it. The optional rescue field identifies an
  immediate heal, escape, close or revive action. This is the model's stated
  purpose, not independent proof of what a button does. Existing spending
  and target checks still apply. Inspect origin=decision in survival.jsonl.
* A reported safe zone expires after 30 seconds. During ordinary play, two
  consecutive stable video readings at 70% HP or higher can cover a full wait
  with a single final screenshot. Damage, uncertainty, low stock or a 3 s
  video gap interrupts it. Without stable video, waits outside safe zones
  are capped at 10 s or 3 s under uncertainty, low stock or damage, sampled
  in at most 2 s slices.
  Capture and browser latency are additional. Thresholds are conservative initial
  settings. Single low readings interrupt waits. Consecutive video observations
  request a fresh decision. No extra System 2 calls are made.
* To disable, unset both VISTA_SURVIVAL and VISTA_FREE_ESCAPE and restart the
  player. The original model contract is preserved. No memory deletion is needed.
* On local CDP, VISTA_CAPTURE_PNG_TRANSFER=1 can reduce CPU time on detailed
  frames by transferring lossless PNG to the player for final WebP encoding.
  This uses more local bandwidth. The default transfer, background samples,
  auditor captures and model image settings are unchanged when disabled.

## Checking HP decisions

Use the player's full track for `bar` and a tight crop of the matching
current/max text for `digits`. When the numbers sit on a horizontal track,
the monitor excludes nearby stacked resources on other rows. It combines
agreeing endpoints by median. On semi-transparent panels, the fill and the
empty tail must both remain visible. Missing or conflicting observations
interrupt long waits. If the model reports low HP against a high bar, a
same-frame OCR fraction with a matching maximum can corroborate the report
before the host vetoes a rescue.

When no gauge or fraction is configured, `register_hud_anchor` provides a
fallback for guard waits. An anchor alone cannot authorize a host tap.
After an urgent sample the video worker waits 0.5 seconds between checks,
plus capture and analysis time. A missing recheck frame can be retried.
If the first target is hidden the worker waits until it sees the target
again, then verifies the current frame before acting. Once a route starts,
uncertain results do not trigger blind retries.

## Optional local escape

Disabled unless a trusted operator supplies VISTA_FREE_ESCAPE pointing to a
read-only JSON file outside model-writable storage. Only authorize tested,
free, non-destructive UI controls. Never use generic confirmation buttons,
purchases, consumables, or controls whose meaning varies across screens.
Use the exact game ID and the basename of the player's memory directory.

```json
{
  "game": "fixture",
  "scope": "fixture-memory",
  "approved_free": true,
  "steps": [{"reference": "field.png", "box": [20, 30, 48, 48]}],
  "safe": {"reference": "town.png", "box": [100, 40, 95, 30]}
}
```

A route has one or two taps. Each box is x, y, width, height. Provide full
reference screenshots. Each target patch must uniquely identify the control
and its context. The final marker must identify safety and be absent before
the escape. Only the center of a matching control can be tapped. The monitor
requires a recent unsafe-zone report, repeated danger and a fresh check.
A mismatched view, pause, recovered stream or uncertain result ends the attempt.
The next model action is discarded to refresh its screenshot. The monitor never
writes to user directives or the audit queue. Inspect origin=escape in
survival.jsonl and verify success against the next full frame.
