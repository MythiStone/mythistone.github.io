---
name: lust-timeline-drift
description: The dungeon lust timeline is a top-20 cut of live route data that changes between builds with no code or static-data change, so a build check must never assert what that cut contains. Use when adding a validation or assumption on FETCH_DUNGEON_LUST_TIMELINE_SQL results in the dungeon generator or the bot.
kind: coupling
files:
  - backend_scripts/databaseConnector.py
  - backend_scripts/generateDungeonPages.py
  - backend_scripts/database.sql
  - discord_bot/cogs/dungeon.py
---

# Lust timeline drifts between builds

`FETCH_DUNGEON_LUST_TIMELINE_SQL` reads the raw route tables directly, with no aggregation
snapshot, and keeps only the 20 most-lusted pull signatures. Those tables change all day: the route
collectors add routes and `ev_purge_old_route_data_incremental` deletes routes older than 28 days.
So which signatures land in the top 20 can change from one build to the next.

Boss pulls split across many signatures because the trash pulled with them varies, while a common
trash pack is one identical signature. In a dungeon where groups lust trash, the best boss
signature sits near the cut and can drop in and out of the top 20.

A sanity check in `generateDungeonPages.py` (for example "boss data is present") therefore runs on
the uncut per-pull rows of `fetch_dungeon_route_pull_lust`, never on the timeline. Otherwise the
build fails on some days and passes on others for the same code.

Related: [[lust-pull-signature]].
