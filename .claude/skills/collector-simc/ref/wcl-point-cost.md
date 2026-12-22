---
name: wcl-point-cost
description: Warcraft Logs bills an events request by the pages and the filter work it causes, not by its fields, so only fewer events or a cheaper filterExpression save points. Use when adding or changing a WCL query or filter, or when the collector runs out of points.
kind: external
files:
  - backend_scripts/wclClient.py
  - backend_scripts/wclCollector.py
---

# What a Warcraft Logs request costs

- A request costs at least 1 point. WCL can combine the aliased `events` fields of one request into
  shared pages, so the events of all aliases together set the number of requests.
  Dropping a small alias saves nothing unless it saves a page.
- `limit` above 10000 is accepted and ignored.
- A `filterExpression` adds compute cost on top. Arithmetic on `resources` adds a few points per
  run. `target.firstSeen` adds about 10, which cancels what the smaller result saves.
- Costs vary between identical requests, so compare variants on several runs. Select
  `rateLimitData { currentRequest }` to get the cost of one request: the hourly total also counts
  what the production collector spends on the same key.

Expression traps: numbers take no decimals, `target.id` is the game's npc id rather than the report's
actor id, and an event without resources compares as 0.

The API and expression docs (`warcraftlogs.com/v2-api-docs`, the help articles on `archon.gg`) refuse
automated fetches. Open them in a browser, where the user may first have to pass a human check.

Related: [[wcl-friendly-damage-filter]].
