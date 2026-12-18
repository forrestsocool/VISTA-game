# Per-game handbook

VISTA_HANDBOOK=1 enables the optional cloud-phone extensions for both the player
and its existing auditor. Leave it unset for the previous tool schemas and
prompts. It is independent of VISTA_SURVIVAL.

## Capture and recall

Use record_fact on the current image with the existing topic, field, state,
value and evidence. Set domain to resources, items, equipment, crafting,
progression, roadmap, farming, market or survival. An optional triggers array
contains exact item names or topic/field pairs. For example, a verified
quest preview can list Helm and Avatar/level as triggers. A matching item
or level observation can then recall the reward before a crafting decision.
A preview never establishes ownership.

The host keeps evidence in the existing game-scoped database and regenerates
handbook/<domain>.md from the 80 newest entries in that domain. Read summaries
with read_guide(query="roadmap") or search the original item label. The hot
recall path uses indexed links and retains the existing 1100-byte ceiling.
The existing audit gets at most six historical equipment/material candidates
and two roadmap entries. No extra audit cycle is scheduled.

## Upgrades and mixed materials

Record an intact equipment target on the current confirmation frame, including
its exact variant and binding. Pass spend.upgrade with item, binding, result
and preview. Only unchanged binding and preservation qualify. List only actual
consumption in costs. Preview accuracy and expected profit still require visual
judgment. Check sale evidence, fees, reserves and alternative uses.

Use the same item label for both binding stacks, recording each separately.
For spend.mixed pass item, recipe (including variant and options) and units.
When an authorized, zero-risk single unit has been dispatched, a larger request
must show the corresponding exact decrease of the bound stack and no change in
the tradable stack on a new frame, with equal unit cost, within 12 events of
the same run. Otherwise the batch is refused. Missing, mislabeled or
misread facts can defeat inference. Never use a probe if the game could consume
protected resources. Existing spending and trading rules still apply.
