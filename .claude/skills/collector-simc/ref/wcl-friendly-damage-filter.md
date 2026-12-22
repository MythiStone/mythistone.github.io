---
name: wcl-friendly-damage-filter
description: The collector fetches only the player hits the pull builder needs, so the WCL filter and the builder's engage and death rules change together, and only full data of every dungeon proves a filter. Use when changing the damage filter, how the builder reads enemy HP, or when a new season brings new dungeons.
kind: coupling
files:
  - backend_scripts/wclCollector.py
  - backend_scripts/wclPullBuilder.py
---

# The player damage filter mirrors the pull builder

`FRIENDLY_DAMAGE_FILTER` decides on WCL's side which hits `track_mobs` ever sees. A builder rule that
starts to read hits in the middle of an enemy's life gets no data for them and raises no error: the
pulls and timings just shift.

Enemies do not all start at full HP. Each dungeon has its own cases (spawns at a fixed percent, adds
that inherit a share of a boss's HP), and summon events carry no HP, so the logs do not announce them.
One dungeon passing says nothing about the next.

To verify a change, or a new season's dungeons, take one run per dungeon, fetch it once with the filter
and once with the `filterExpression` removed, and compare the `run_deltas` of both. `--dry-run --cache`
stores filtered events, so its cache cannot serve as the full side. Differences only in `npc_alive_ms`
and `npc_engaged` are harmless, as no page reads them.

Related: [[wcl-point-cost]].
