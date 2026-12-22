import html
import json
import multiprocessing
import multiprocessing.connection
import os
import re
import sys
import traceback
from collections import Counter, defaultdict

from jinja2 import Environment, FileSystemLoader, Template, select_autoescape

import databaseConnector
import commonUtils
from commonUtils import slugify, build_consumable_slug_map, rank_run_entries  # noqa: F401 - re-exported

# Whitespace and markup inside these must reach the browser untouched.
_VERBATIM_RE = re.compile(r"<(script|style|pre|textarea)\b.*?</\1\s*>", re.S | re.I)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_IMG_RE = re.compile(r"<img\b(?![^>]*\bloading\s*=)", re.I)
_LINE_BREAK_RE = re.compile(r"[ \t]*\r?\n\s*")


def _shrink_markup(chunk):
    chunk = _COMMENT_RE.sub("", chunk)
    # Unquoted values on purpose: an <img> written inside a quoted attribute (an
    # html tooltip) would have that attribute closed by a quote added here.
    chunk = _IMG_RE.sub("<img loading=lazy decoding=async", chunk)
    # A newline is still whitespace between inline elements, so collapsing each
    # line break plus its indentation to one newline never changes the layout.
    return _LINE_BREAK_RE.sub("\n", chunk)


def postprocess_html(html):
    """Shrink a rendered page: drop comments and indentation, and make every
    <img> without its own ``loading`` attribute lazy. Spec pages carry thousands
    of icons inside collapsed panels, and indentation was about a third of their
    bytes. Set ``loading="eager"`` on an image in a template to opt it out."""
    out = []
    pos = 0
    for block in _VERBATIM_RE.finditer(html):
        out.append(_shrink_markup(html[pos:block.start()]))
        out.append(block.group(0))
        pos = block.end()
    out.append(_shrink_markup(html[pos:]))
    return "".join(out)


class _PageTemplate(Template):
    """Runs postprocess_html over every top-level page render. Includes and
    macro imports never go through render(), so only whole pages are touched."""

    def render(self, *args, **kwargs):
        rendered = super().render(*args, **kwargs)
        if (self.name or "").endswith(".html"):
            return postprocess_html(rendered)
        return rendered


class RenderPool:
    """Runs CPU-only page renders in forked children while the caller fetches the
    next page's data, so rendering uses every core and the database still sees
    one query at a time. A fork inherits the page data without pickling it.
    Windows cannot fork, so there each render runs inline."""

    def __init__(self):
        self._workers = os.cpu_count() or 1
        self._running = {}
        self._fork = None if sys.platform == "win32" else multiprocessing.get_context("fork")

    def submit(self, label, render):
        """``render()`` writes its page itself and must not touch the database."""
        if self._fork is None:
            render()
            return
        while len(self._running) >= self._workers:
            self._reap()
        lookups = commonUtils.LenientLookup.live()
        receiver, sender = self._fork.Pipe(duplex=False)
        child = self._fork.Process(target=self._child, args=(render, lookups, sender))
        child.start()
        sender.close()
        self._running[receiver] = (label, child, lookups)

    def finish(self):
        """Wait for every render. Call before the generator exits: a failed one raises here."""
        while self._running:
            self._reap()

    @staticmethod
    def _child(render, lookups, sender):
        # The parent keeps using the inherited sockets, a query from here would corrupt them.
        databaseConnector.CONNECTION_POOL = None
        try:
            render()
        except BaseException:
            traceback.print_exc()
            raise SystemExit(1)
        sender.send([lookup.unknown for lookup in lookups])

    def _reap(self):
        for receiver in multiprocessing.connection.wait(list(self._running)):
            label, child, lookups = self._running.pop(receiver)
            try:
                unknown = receiver.recv()
            except EOFError:
                unknown = None
            receiver.close()
            child.join()
            if unknown is None or child.exitcode:
                raise RuntimeError(f"Rendering {label} failed (exit code {child.exitcode})")
            # report_unknown_ids() runs in this process
            for lookup, ids in zip(lookups, unknown):
                lookup.unknown |= ids


def make_jinja_env(template_dir, extensions=None):
    """Shared Environment for every page generator.

    trim_blocks/lstrip_blocks keep block tags from leaving blank lines and stray
    indentation in the output. A block tag now eats the newline after it, so inline
    text that continues after a tag needs an explicit space.
    """
    env = Environment(
        loader=FileSystemLoader(template_dir),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
        extensions=extensions or [],
    )
    env.template_class = _PageTemplate
    env.globals["ROLE_ICONS"] = ROLE_ICONS
    return env


def load_notifications(lookup_dir):
    """Split notifications.json: returns the non-dismissible entries for the static
    template and writes the dismissible ones to assets/json/notifications.json, which
    notifications.js fetches so they never flash when already dismissed and stay out
    of the crawled HTML.
    """
    with open(os.path.join(lookup_dir, "notifications.json"), "r", encoding="utf-8") as f:
        notifications = json.load(f)
    dismissible = []
    for n in notifications:
        if n.get("dismissible"):
            # Key rule must stay stable: it is what visitors' localStorage dismissals match.
            dismissible.append({**n, "key": n.get("id") or f"{n['message']}|{n.get('link') or ''}"})
    os.makedirs("assets/json", exist_ok=True)
    with open("assets/json/notifications.json", "w", encoding="utf-8") as f:
        json.dump(dismissible, f, separators=(",", ":"))
    return [n for n in notifications if not n.get("dismissible")]


ROLE_FOLDERS = {
    "0": "Tank",
    "1": "Healer",
    "2": "Dps",
}
# Material Symbols icon per role name, shared by the sidenav and the dungeon boss modal.
ROLE_ICONS = {
    "Tank": "shield",
    "Healer": "health_cross",
    "Dps": "swords",
}

# S..F letters, index-aligned with tierMath / snapshotTrends (0 = S = best).
TIER_LETTERS = ["S", "A", "B", "C", "D", "F"]

# Feeds whose entities carry an S..F tier (movement = tier change); everything
# else is ranked (movement = rank-position change). Mirrors snapshotTrends.py.
TIERED_FEEDS = {"spec", "dungeon", "buff", "sim"}

# Of the tiered feeds, these render in "tier" display mode: current tier badge
# only, plus a prev->now change badge when the tier moved. No "% behind #1"
# number, no green/red delta. The sim feed is tiered but stays in "pct" mode
# (it keeps "% behind #1" + the tier-change badge, an explicit earlier ask).
TIER_MODE_FEEDS = {"spec", "dungeon", "buff"}

# How many top movers the bar shows. Kept wide enough that the marquee never
# clones the single .trends-seq within one viewport (which would repeat an item).
TREND_LIMIT = 12
# Ignore sub-threshold popularity wobble so the bar shows real movement.
TREND_MIN_DELTA = 0.05
# Max npc portraits shown for a dungeon "lusted pull" cluster before a "+N" chip.
NPC_CLUSTER_CAP = 4

# Item-subpage per-item ranked feeds. Their long tail includes ~0%-usage entries
# that are noise on the bar, so they need a popularity floor (unless they actually
# moved this week).
ITEM_SUB_FEEDS = {"item_spec", "item_gem", "item_embellishment", "item_missive", "item_variant"}
ITEM_SUB_MIN_POP = 0.5

# How many manifest entries the items/consumables browse pages server-render for
# SEO/no-JS. KEEP IN SYNC with PAGE_SIZE in assets/js/items.js and
# assets/js/consumables.js (no build step, so this can't be a shared constant).
BROWSE_SSR_PAGE_SIZE = 60


def build_item_slug_map(item_lookup):
    """Map every item id to a URL slug derived from its name.

    Item names are not guaranteed unique. When a slug is shared by more than one
    item, *all* of the colliding items get ``<slug>-<id>`` so the result is
    unambiguous and independent of iteration order (a stable map for a given set
    of items). Built purely from item names, so any generator that loads the same
    equippable-items lookup produces an identical map regardless of run order.
    """
    base = {}
    counts = {}
    for iid, item in item_lookup.items():
        slug = slugify(item.get("name", "")) or str(iid)
        base[iid] = slug
        counts[slug] = counts.get(slug, 0) + 1
    return {
        iid: (f"{slug}-{iid}" if counts[slug] > 1 else slug)
        for iid, slug in base.items()
    }


# Synthetic Raidbots instance ids shared by every item of their kind rather than
# pointing at a real journal instance.
TIER_SET_INSTANCE_ID = -87  # tier set pieces
PVP_INSTANCE_ID = -85       # PvP / gladiator gear


def build_source_lookups(item_lookup, dungeon_lookup, raids_json):
    """Classify every item's Raidbots ``sources`` into dungeon keys / raid ids
    plus a flat token set, shared by the item pages and the spec pages so the two
    never drift.

    Returns ``(dungeons_map, raids_map, source_dungeons_by_item,
    source_raids_by_item, source_tokens_by_item)``:

    - ``dungeons_map`` / ``raids_map`` flatten the locale ``name`` dicts to
      ``en_US`` and expose ``slug`` (+ dungeon ``short``, raid ``bosses``) for
      resolving display objects.
    - ``source_dungeons_by_item`` maps ``int item_id -> [dungeon_key, ...]``.
    - ``source_raids_by_item`` maps ``int item_id -> {raid_id: [encounter_id_str, ...]}``.
    - ``source_tokens_by_item`` maps ``int item_id -> [token, ...]`` for the
      browse-page filter (``d:<key>`` / ``r:<rid>`` / ``b:<rid>:<enc>`` /
      ``crafted`` / ``tier`` / ``pvp`` / ``other``).

    ``raids_json`` may be an empty dict (raids.json absent early season); raid
    sources simply won't appear.
    """
    dungeons_map = {}
    for did, d in dungeon_lookup.items():
        name = d.get("name")
        if isinstance(name, dict):
            name = name.get("en_US") or next(iter(name.values()), did)
        dungeons_map[str(did)] = {
            "name": name,
            "slug": d.get("slug"),
            # dungeons.json carries the abbreviation under raiderio_short_name.
            "short": d.get("raiderio_short_name") or d.get("short_name") or name,
            "icon": d.get("icon"),
        }

    raids_map = {}
    for rid, r in (raids_json or {}).items():
        name = r.get("name")
        if isinstance(name, dict):
            name = name.get("en_US") or next(iter(name.values()), rid)
        bosses = {}
        for enc_id, b in (r.get("bosses") or {}).items():
            bname = b.get("name")
            if isinstance(bname, dict):
                bname = bname.get("en_US") or next(iter(bname.values()), enc_id)
            # Boss portrait icon filename (data/icons/boss_<enc>.png), written by
            # fetchRaidData; absent for a boss whose creature display id is unknown.
            bosses[str(enc_id)] = {"name": bname, "slug": b.get("slug"), "icon": b.get("icon")}
        raids_map[str(rid)] = {
            "name": name,
            "slug": r.get("slug"),
            "icon": r.get("icon"),
            "order": r.get("order", 0),
            "bosses": bosses,
        }

    # Each Raidbots "sources" entry carries an instanceId (dungeon or raid journal
    # instance) and an encounterId (the boss). Resolve those to our dungeon keys /
    # raid ids and emit a flat set of source tokens per item, which the browse-page
    # filter matches by set intersection. Keyed by int item id to match slug_map.
    instance_to_dungeon = {}
    for did, d in dungeon_lookup.items():
        jii = d.get("journal_instance_id")
        if jii is not None:
            instance_to_dungeon[int(jii)] = str(did)

    source_dungeons_by_item = {}
    source_raids_by_item = {}
    source_tokens_by_item = {}
    for iid, itm in item_lookup.items():
        dids = []
        raids_for_item = {}   # raid id -> set(encounter id)
        tokens = []
        for src in itm.get("sources", []) or []:
            inst = src.get("instanceId")
            did = instance_to_dungeon.get(inst)
            if did:
                if did not in dids:
                    dids.append(did)
                tok = f"d:{did}"
                if tok not in tokens:
                    tokens.append(tok)
                continue
            rid = str(inst) if inst is not None and str(inst) in raids_map else None
            if rid:
                rtok = f"r:{rid}"
                if rtok not in tokens:
                    tokens.append(rtok)
                bucket = raids_for_item.setdefault(rid, set())
                enc = src.get("encounterId")
                if enc is not None and str(enc) in raids_map[rid]["bosses"]:
                    bucket.add(str(enc))
                    btok = f"b:{rid}:{enc}"
                    if btok not in tokens:
                        tokens.append(btok)

        crafted = "profession" in itm
        if crafted:
            tokens.append("crafted")
        is_tier = any(src.get("instanceId") == TIER_SET_INSTANCE_ID
                      for src in (itm.get("sources", []) or []))
        if is_tier:
            tokens.append("tier")
        is_pvp = any(src.get("instanceId") == PVP_INSTANCE_ID
                     for src in (itm.get("sources", []) or []))
        if is_pvp:
            tokens.append("pvp")
        if not dids and not raids_for_item and not crafted and not is_tier and not is_pvp:
            tokens.append("other")

        if dids:
            source_dungeons_by_item[iid] = dids
        if raids_for_item:
            source_raids_by_item[iid] = {r: sorted(encs) for r, encs in raids_for_item.items()}
        source_tokens_by_item[iid] = tokens

    return (dungeons_map, raids_map, source_dungeons_by_item,
            source_raids_by_item, source_tokens_by_item)


def resolve_item_sources(iid, item_lookup, dungeons_map, raids_map,
                         source_dungeons_by_item, source_raids_by_item):
    """Resolve one item's classified sources into the display objects the
    templates consume: ``{source_dungeons, source_raids, crafted}``. ``iid`` must
    be the int item id used by ``build_source_lookups``."""
    source_dungeons = [
        {"id": did, "name": dungeons_map[did]["name"],
         "slug": dungeons_map[did]["slug"], "short": dungeons_map[did]["short"]}
        for did in source_dungeons_by_item.get(iid, [])
        if did in dungeons_map
    ]
    source_raids = []
    for rid, enc_ids in source_raids_by_item.get(iid, {}).items():
        if rid not in raids_map:
            continue
        rinfo = raids_map[rid]
        source_raids.append({
            "id": rid,
            "name": rinfo["name"],
            "slug": rinfo["slug"],
            "bosses": [
                {"id": e, "name": rinfo["bosses"][e]["name"], "slug": rinfo["bosses"][e]["slug"]}
                for e in enc_ids if e in rinfo["bosses"]
            ],
        })
    crafted = "profession" in item_lookup.get(iid, {})
    return {"source_dungeons": source_dungeons, "source_raids": source_raids, "crafted": crafted}


def build_item_source_map(item_lookup, dungeon_lookup, raids_json):
    """Spec-page convenience: ``int item_id -> {source_dungeons, source_raids,
    crafted}`` for every item that has a displayable source (a dungeon, a raid, or
    a profession). Items with no loot source are omitted so the map stays small
    and ``item_sources.get(id)`` is falsy for them."""
    (dungeons_map, raids_map, source_dungeons_by_item,
     source_raids_by_item, _tokens) = build_source_lookups(
        item_lookup, dungeon_lookup, raids_json)
    out = {}
    for iid, itm in item_lookup.items():
        if (iid in source_dungeons_by_item or iid in source_raids_by_item
                or "profession" in itm):
            out[iid] = resolve_item_sources(
                iid, item_lookup, dungeons_map, raids_map,
                source_dungeons_by_item, source_raids_by_item)
    return out


def generateDungeonNav(dungeons):
    dungeon_nav = []
    for d_id, d_data in dungeons.items():
        icon = d_data.get("icon")
        dungeon_nav.append({
            "name": d_data["name"]["en_US"],
            "url": f"/dungeons/{d_data['slug']}",
            "icon": commonUtils.dungeon_nav_icon(icon) if icon else None,
        })
    dungeon_nav.sort(key=lambda x: x["name"])
    return dungeon_nav

# ---------------------------------------------------------------------------
# "Top Trends" bar
#
# build_trends() reads the latest two weekly snapshots (databaseConnector /
# trend_snapshot) for the feeds a page cares about, diffs them, and returns the
# biggest movers as render-ready dicts. Presentation (icon/href) is resolved
# here from the same lookups the pages already load, so templates/trends_bar.html
# stays dumb. When fewer than two weeks exist (e.g. season start) it returns [],
# and the partial renders nothing.
# ---------------------------------------------------------------------------

_COMBO_LABELS = {
    "set_combo": "Tier-set combo",
    "embellishment_combo": "Embellishment combo",
    "crafted_combo": "Crafted combo",
    "gem_combo": "Gem combo",
}


def trend_feeds_for_index():
    """Global spec + dungeon + group-buff movement (the index bar)."""
    return [("spec", ""), ("dungeon", ""), ("buff", "")]


def trend_feeds_for_spec(spec_id):
    """A single spec's own talents / gear / combos (the spec-page bar)."""
    gk = str(spec_id)
    return [
        (feed, gk)
        for feed in (
            "talent", "item", "embellishment", "gem", "crafted", "missive",
            "set_combo", "embellishment_combo", "crafted_combo", "gem_combo",
        )
    ]


def trend_feeds_for_comps():
    """The comps-page bar: the "best for high keys" archetype families (same data
    as the page's "Best for Highest Keys" card) shown as rank movement, plus the
    globally popular archetype families (the "Most Popular" card). Two feeds so the
    bar fills 12 without the duplication the small high-key family set alone would
    produce, and each feed mirrors one of the page's two comp cards. The rank-1
    high-key family is "meta" purely by being #1 (no separate flag). The popular
    ``archetype`` feed here is the global 'all' context; the dungeon page uses the
    same feed keyed per dungeon."""
    return [("archetype_hk", "all"), ("archetype", "all")]


def trend_feeds_for_dungeon(dungeon_id):
    """A dungeon's popular team-comp archetype, most-lusted pull and best-loot
    movement (the dungeon-page bar)."""
    gk = str(dungeon_id)
    return [("archetype", gk), ("pull", gk), ("loot", gk)]


def trend_feeds_for_items():
    """Global per-slot item share movement (the items list-page bar)."""
    return [("item", "")]


def trend_feeds_for_item(item_id):
    """A single item's used-by-specs / gems / embellishments / missives / ilvl
    variant movement (the item subpage bar). Feeds with no data for the item
    resolve to nothing and self-hide."""
    gk = str(item_id)
    return [
        ("item_spec", gk), ("item_gem", gk), ("item_embellishment", gk),
        ("item_missive", gk), ("item_variant", gk),
    ]


def trend_feeds_for_consumables():
    """Global per-category consumable share movement (the consumables list-page
    bar)."""
    return [("consumable", "")]


def trend_feeds_for_consumable(item_id):
    """A single consumable's used-by-specs movement (the consumable subpage bar).
    Resolves to nothing and self-hides for a consumable with no snapshot rows."""
    return [("consumable_spec", str(item_id))]


def _maybe_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _icon_src(icon_file, ext="jpg"):
    """Mirror the templates' /data/icons/<file>.<ext> convention. Spec/buff icons
    are .jpg; item/talent/gem/embellishment icons are .png; dungeon icons already
    carry their extension. Passes through absolute paths / URLs and names that
    already include an extension."""
    if not icon_file:
        return None
    s = str(icon_file)
    if s.startswith(("http://", "https://", "/")):
        return s
    if s.endswith((".png", ".jpg")):
        return "/data/icons/" + s
    return f"/data/icons/{s}.{ext}"


def _name_str(name, fallback):
    if isinstance(name, dict):
        return name.get("en_US") or fallback
    return name or fallback


def _parse_npc_pulls(csv_ids, lookup):
    """Parse a dungeon pull signature (``<npc_id>:<count>,...``) into an ordered
    list of ``{npc_id, name, count}`` entries, the npc name resolved via ``lookup``
    (the ``en_US`` npc-name map). The single composition parser shared by the bar's
    npc icon cluster and its composition tooltip, so the two never drift from the
    dungeon page's Most Lusted Pulls card."""
    parsed = []
    for raw in (csv_ids or "").split(","):
        key = raw.strip()
        if not key:
            continue
        parts = key.split(":")
        npc_id = parts[0].strip()
        if not npc_id:
            continue
        try:
            count = int(parts[1]) if len(parts) > 1 else 1
        except (TypeError, ValueError):
            count = 1
        name = lookup.get(npc_id) or lookup.get(_maybe_int(npc_id))
        if isinstance(name, dict):
            name = _name_str(name.get("name"), f"NPC {npc_id}")
        parsed.append({"npc_id": npc_id, "name": name or f"NPC {npc_id}", "count": count})
    return parsed


def _npc_composition_text(csv_ids, lookup):
    """The full pull composition as plain text ("2x Foo, Bar, 3x Baz"), mirroring
    the ``{cnt}x {name}`` rows of the dungeon page's Most Lusted Pulls card. Used as
    the bar pull entry's tooltip so it carries the same information as the card
    (uncapped, unlike the icon cluster)."""
    return ", ".join(
        (f"{p['count']}x {p['name']}" if p["count"] > 1 else p["name"])
        for p in _parse_npc_pulls(csv_ids, lookup)
    )


def _npc_composition_html(csv_ids, lookup):
    """Rich tooltip body for a dungeon lusted-pull entry: one row per npc laid out as
    [portrait icon | "{count}x {name}"], built from the same _parse_npc_pulls data and
    portrait source (/data/icons/npc_<id>.png) as the Most Lusted Pulls card. Uses only
    div/span/img + classes so it survives Bootstrap's default tooltip sanitizer (which
    strips <table> and style attributes). Dynamic names are html-escaped; the template
    passes the result through Jinja attribute autoescape into data-bs-title, and
    Bootstrap decodes it back for innerHTML."""
    rows = []
    for p in _parse_npc_pulls(csv_ids, lookup):
        text = f"{p['count']}x {p['name']}" if p["count"] > 1 else p["name"]
        rows.append(
            '<div class="pull-tip-row">'
            f'<img class="pull-tip-icon" src="/data/icons/npc_{html.escape(str(p["npc_id"]))}.png" alt="" width="24" height="24">'
            f'<span class="pull-tip-name">{html.escape(text)}</span></div>'
        )
    return '<div class="pull-tip">' + "".join(rows) + "</div>" if rows else ""


def _set_combo_text(csv_ids, item_to_set, set_meta):
    """Aggregate a tier-set combo's worn pieces by item-set NAME with counts, e.g.
    "4x Relentless Rider's Lament 2x Warmonger's Plate" (count = equipped pieces of that
    set). Uses the item-sets catalog membership (commonUtils.load_tier_sets item_to_set)
    so the set_combo tooltip reads by set rather than listing each individual piece."""
    counts = {}
    order = []
    for raw in (csv_ids or "").split(","):
        key = raw.strip()
        if not key:
            continue
        sid = (item_to_set or {}).get(_maybe_int(key))
        name = (set_meta.get(sid) or {}).get("name") if sid is not None and set_meta else None
        name = name or "Other"
        if name not in counts:
            counts[name] = 0
            order.append(name)
        counts[name] += 1
    return " ".join(f"{counts[n]}x {n}" for n in order)


def _combo_composition_text(csv_ids, lookup, kind="item"):
    """Enumerate a gear combo's constituent names ("Foo, Bar, Baz") for the bar's
    combo tooltip, mirroring the spec page's combo rendering. ``kind`` picks the
    name field exactly like ``_resolve_icon_cluster`` — spec ids for group comps,
    item / gem / embellishment ids (name or itemName) for gear combos — so the two
    never drift. Uncapped, unlike the icon cluster."""
    names = []
    for raw in (csv_ids or "").split(","):
        key = raw.strip()
        if not key:
            continue
        meta = lookup.get(key) or lookup.get(_maybe_int(key)) or {}
        if kind == "spec":
            names.append(_name_str(meta.get("name"), f"Spec {key}"))
        else:
            names.append(_name_str(meta.get("name") or meta.get("itemName"), f"Item {key}"))
    return ", ".join(names)


def _resolve_icon_cluster(csv_ids, lookup, kind="item", limit=6):
    """A comp/combo is a comma-separated list of ids (spec ids for group comps,
    item ids for gear combos). Resolve each to {icon, name} so the bar can render
    the same mini-icon cluster the spec/dungeon pages use. Spec icons are .jpg
    (via SpellIconFileId); item/gem/embellishment icons are .png (via `icon`).

    ``kind="npc"`` parses a dungeon pull signature (``<npc_id>:<count>,...``): each
    entry resolves to the dungeon-page portrait icon ``/data/icons/npc_<id>.png``
    (``lookup`` is the ``en_US`` npc-name map) and carries ``count`` so the bar can
    render a per-mob multiplicity badge when count > 1. A pull can contain many mobs,
    so the npc cluster is capped at ``NPC_CLUSTER_CAP`` portraits and a trailing
    ``{"overflow": N}`` chip carries the count of mobs beyond the cap."""
    if kind == "npc":
        parsed = _parse_npc_pulls(csv_ids, lookup)
        out = [{"icon": f"/data/icons/npc_{p['npc_id']}.png",
                "name": p["name"], "count": p["count"]}
               for p in parsed[:NPC_CLUSTER_CAP]]
        if len(parsed) > NPC_CLUSTER_CAP:
            out.append({"overflow": len(parsed) - NPC_CLUSTER_CAP})
        return out
    out = []
    for raw in (csv_ids or "").split(","):
        key = raw.strip()
        if not key:
            continue
        meta = lookup.get(key) or lookup.get(_maybe_int(key)) or {}
        if kind == "spec":
            icon = _icon_src(meta.get("SpellIconFileId"))
            name = _name_str(meta.get("name"), f"Spec {key}")
        else:
            icon = _icon_src(meta.get("icon"), ext="png")
            name = _name_str(meta.get("name"), f"Item {key}")
        out.append({"icon": icon, "name": name})
        if len(out) >= limit:
            break
    return out


def _resolve_entry(feed, entity_key, label, lookups):
    """Turn a raw snapshot entity into {label, icon, href, css, comp_specs}."""
    specs = lookups.get("specs", {})
    classes = lookups.get("classes", {})
    dungeons = lookups.get("dungeons", {})
    buffs = lookups.get("buffs", {})
    items = lookups.get("items", {})
    talents = lookups.get("talents", {})
    npcs = lookups.get("npcs", {})
    tier_item_to_set = lookups.get("tier_item_to_set", {})
    tier_set_meta = lookups.get("tier_set_meta", {})
    role_lookup = lookups.get("role_lookup", ROLE_FOLDERS)

    out = {"label": label or str(entity_key), "icon": None, "href": None,
           "css": None, "icons": None}

    if feed in ("spec", "sim", "item_spec", "consumable_spec"):
        meta = specs.get(str(entity_key)) or {}
        name = _name_str(meta.get("name"), str(entity_key))
        cls = classes.get(str(meta.get("classID"))) or {}
        role = role_lookup.get(str(meta.get("role"))) or role_lookup.get(meta.get("role"))
        out["label"] = name
        out["icon"] = _icon_src(meta.get("SpellIconFileId"))
        if name and cls.get("name") and role:
            out["href"] = f"/classes/{role}/{name}_{cls['name']}"
        out["css"] = (cls.get("name") or "").replace(" ", "") or None
    elif feed == "dungeon":
        meta = dungeons.get(str(entity_key)) or {}
        out["label"] = _name_str(meta.get("name"), str(entity_key))
        out["icon"] = _icon_src(meta.get("icon"))
        if meta.get("slug"):
            out["href"] = f"/dungeons/{meta['slug']}"
    elif feed == "buff":
        meta = buffs.get(entity_key) or buffs.get(_maybe_int(entity_key)) or {}
        out["label"] = meta.get("name") or meta.get("display_name") or out["label"]
        out["icon"] = _icon_src(meta.get("icon") or meta.get("icon_file"))
    elif feed in ("archetype", "archetype_hk"):
        # team-comp archetype: label carries the displayed core comp (a list of spec
        # ids) -> cluster of spec icons, same rendering as a raw group comp.
        # archetype_hk (comps page) is the "best for high keys" family, a plain ranked
        # feed: the rank-1 family is "meta" purely by sitting at #1, shown via its rank.
        out["icons"] = _resolve_icon_cluster(label, specs, kind="spec")
        out["label"] = "Archetype"
    elif feed == "pull":
        # dungeon most-lusted pull: label is the pull signature "<npc>:<count>,..."
        # -> capped cluster of npc portrait icons, each with its per-mob multiplicity.
        # cluster_kind tags the portraits so the template renders them uncropped
        # (rectangular webthumbs) rather than circle-cropped like spec/item icons.
        out["icons"] = _resolve_icon_cluster(label, npcs, kind="npc")
        out["cluster_kind"] = "npc"
        out["label"] = "Lusted pull"
        # Rich tooltip box: one [portrait | "{count}x {name}"] row per npc, same info /
        # portrait source as the Most Lusted Pulls card (the icon cluster above is
        # capped/overflowed). tooltip stays as a plain-text fallback for aria/no-JS.
        out["tooltip"] = _npc_composition_text(label, npcs)
        out["tooltip_html"] = _npc_composition_html(label, npcs)
    elif feed == "comp":
        # group comp: a list of spec ids -> cluster of spec icons
        out["icons"] = _resolve_icon_cluster(label, specs, kind="spec")
        out["label"] = _COMBO_LABELS.get(feed, "Comp")
    elif feed in ("set_combo", "embellishment_combo", "crafted_combo", "gem_combo"):
        # gear combo: a list of item ids -> cluster of item icons, exactly like
        # build_comps renders on the spec page.
        out["icons"] = _resolve_icon_cluster(label, items, kind="item")
        out["label"] = _COMBO_LABELS.get(feed, "Build")
        if feed == "set_combo":
            # Tier-set combos read by SET name with counts ("4x SetA 2x SetB"), bucketed
            # via the item-sets catalog membership, not as a list of individual pieces.
            out["tooltip"] = _set_combo_text(label, tier_item_to_set, tier_set_meta) or out["label"]
        else:
            # Other combos enumerate their constituent item names ("Embellishment
            # combo: Foo, Bar"), the same names the spec page combos show.
            members = _combo_composition_text(label, items, kind="item")
            out["tooltip"] = f"{out['label']}: {members}" if members else out["label"]
    elif feed in ("item", "embellishment", "gem", "crafted", "missive", "loot",
                  "item_gem", "item_embellishment", "item_missive"):
        # any single-item feed: entity_key is the bare id (the global item feed
        # keys it as "<slot>:<item_id>", so take the last segment). Gems come from
        # the enchant catalog and carry itemName/itemIcon instead of name/icon.
        item_id = str(entity_key).split(":")[-1]
        meta = items.get(item_id) or items.get(_maybe_int(item_id)) or {}
        name = _name_str(meta.get("name") or meta.get("itemName"), f"Item {item_id}")
        out["label"] = name
        out["icon"] = _icon_src(meta.get("icon") or meta.get("itemIcon"), ext="png")
        if meta.get("name") or meta.get("itemName"):
            out["href"] = f"/items/{slugify(name)}"
        if str(item_id).isdigit():
            out["wowhead"] = f"item={item_id}"
    elif feed == "consumable":
        consumables = lookups.get("consumables", {})
        item_id = str(entity_key).split(":")[-1]
        meta = consumables.get(item_id) or consumables.get(_maybe_int(item_id)) or {}
        out["label"] = _name_str(meta.get("name"), f"Item {item_id}")
        out["icon"] = _icon_src(meta.get("icon"), ext="png")
        if meta.get("slug"):
            out["href"] = f"/consumables/{meta['slug']}"
        if str(item_id).isdigit():
            out["wowhead"] = f"item={item_id}"
    elif feed == "item_variant":
        # ilvl variant of one item: entity_key is "<item_id>:<ilvl>". The item page
        # renders these as an ilvl text badge (not an icon), so the bar mirrors that:
        # no icon, the ilvl carried as variant_label; keep the item link + tooltip.
        item_id = str(entity_key).split(":")[0]
        meta = items.get(item_id) or items.get(_maybe_int(item_id)) or {}
        item_name = _name_str(meta.get("name") or meta.get("itemName"), f"Item {item_id}")
        out["label"] = label or item_name
        out["variant_label"] = label or "Variant"
        if meta.get("name") or meta.get("itemName"):
            out["href"] = f"/items/{slugify(item_name)}"
        if str(item_id).isdigit():
            out["wowhead"] = f"item={item_id}"
    elif feed == "talent":
        tid = str(entity_key).split(":")[-1]
        meta = talents.get(tid) or talents.get(_maybe_int(tid))
        if isinstance(meta, dict):
            out["label"] = _name_str(meta.get("name"), f"Talent {tid}")
            out["icon"] = _icon_src(meta.get("icon"), ext="png")
            spell_id = meta.get("spellId")
            if spell_id:
                out["wowhead"] = f"spell={spell_id}"
                # Talents have no internal page, so without an href the entry renders
                # as a <span>, and Wowhead power.js only tooltips ANCHOR elements. Link
                # to the Wowhead spell page (same as the talent-tree node) so the entry
                # is an <a> and the tooltip activates. External => template opens it in
                # a new tab.
                out["href"] = f"https://www.wowhead.com/spell={spell_id}"
        else:
            out["label"] = meta or f"Talent {tid}"
    return out


_LIVE_INDEX_CACHE = (None, None)


def _live_index(live):
    """(feed, group_key) -> {entity_key: record} for a live snapshot, memoized on
    the live object's identity (one entry, since a build reuses one live object)."""
    global _LIVE_INDEX_CACHE
    if _LIVE_INDEX_CACHE[0] is live:
        return _LIVE_INDEX_CACHE[1]
    index = {}
    for r in live.get("records", []):
        index.setdefault((r["feed"], r["group_key"]), {})[r["entity_key"]] = r
    _LIVE_INDEX_CACHE = (live, index)
    return index


_PREV_TREND_WEEK_CACHE = {}


def _prev_trend_week(conn, live_week_id):
    """(prev_week, {(feed, group_key): {entity_key: row}}) for the stored baseline
    older than ``live_week_id``, fetched once per process: the item build alone
    calls build_trends hundreds of times, and nothing writes an older week during
    a build."""
    if live_week_id not in _PREV_TREND_WEEK_CACHE:
        # Own plain (tuple) cursor: the fetchers index rows positionally, but callers
        # may hand us a dictionary=True cursor (e.g. the dungeon generator).
        cursor = conn.cursor()
        prev_week = databaseConnector.fetch_prev_trend_week(conn, cursor, live_week_id)
        rows = {} if prev_week is None else databaseConnector.fetch_trend_week(conn, cursor, prev_week)
        cursor.close()
        _PREV_TREND_WEEK_CACHE[live_week_id] = (prev_week, rows)
    return _PREV_TREND_WEEK_CACHE[live_week_id]


def build_trends(conn, cursor, feeds, lookups, limit=TREND_LIMIT, live_records=None):
    """Diff the CURRENT live values against last week's stored snapshot and return
    up to ``limit`` render-ready movers, biggest movement first.

    The "now" side is the live values snapshotTrends computed for this build and
    wrote to TRENDS_LIVE_PATH — never persisted to the DB, so the displayed number
    stays fresh through the week. The "prev" side is the most recent stored weekly
    baseline strictly older than the live week (i.e. the previous reset week).
    Movement = tier change (tiered feeds) or rank change (ranked feeds) + the
    popularity delta. Returns [] until a previous week's snapshot exists.

    ``live_records`` lets a producer that owns a feed the snapshot step can't see
    (the sim tierlist: its DPS results aren't present when snapshotTrends runs)
    pass its own ``{"week_id", "records"}`` "now" side instead of the build-local
    JSON. When omitted, the JSON is used as before."""
    live = live_records if live_records is not None else _load_live_trends()
    if not live:
        return []
    prev_week, prev_by_group = _prev_trend_week(conn, live["week_id"])
    if prev_week is None:
        return []

    # Index the live "now" records by (feed, group_key) -> {entity_key: record}.
    # Cached on the live object's identity so the thousands of per-item build_trends
    # calls on the items build reuse one index instead of rebuilding it each page.
    live_by_group = _live_index(live)

    movers = []
    for feed, group_key in feeds:
        gk = str(group_key)
        now = live_by_group.get((feed, gk), {})
        prev = prev_by_group.get((feed, gk), {})

        tiered = feed in TIERED_FEEDS
        tier_mode = feed in TIER_MODE_FEEDS
        # The comps bar META badge marks the single current #1 high-key family. Pick
        # exactly one entity (the lowest live rank_pos) so ties / a jittered debug
        # live snapshot can't crown several. Production ranks are unique so this is
        # just the rank_pos == 1 family.
        meta_ek = None
        if feed == "archetype_hk" and now:
            meta_ek = min(now, key=lambda k: now[k].get("rank_pos") or 1_000_000)
        for ek, n in now.items():
            p = prev.get(ek)

            if tiered:
                # popularity is "% behind #1" (0 = leader, larger = further behind),
                # so an improvement is the gap shrinking: delta = prev_behind -
                # now_behind. Positive => closed the gap => up/green (toward S / #1).
                delta = (p["popularity"] - n["popularity"]) if p else 0.0
                t_now, t_prev = n["tier"], (p["tier"] if p else None)
                changed = t_prev is not None and t_now != t_prev
                tier_now = TIER_LETTERS[t_now] if t_now is not None and 0 <= t_now < len(TIER_LETTERS) else None
                tier_prev = TIER_LETTERS[t_prev] if t_prev is not None and 0 <= t_prev < len(TIER_LETTERS) else None
                moved = 0 if t_prev is None else (t_prev - t_now)  # +ve = climbed toward S
            else:
                # ranked (share-%) feeds keep their existing semantics: up = larger.
                delta = n["popularity"] - (p["popularity"] if p else 0.0)
                r_now, r_prev = n["rank_pos"], (p["rank_pos"] if p else None)
                changed = r_prev is not None and r_now != r_prev
                tier_now = tier_prev = None
                moved = 0 if r_prev is None else (r_prev - r_now)  # +ve = climbed

            # The current #1 high-key family is the META comp (comps bar); always let
            # it in so the badge shows even when its rank didn't move this week.
            is_meta_entry = meta_ek is not None and ek == meta_ek

            # Item-subpage feeds carry a long tail of ~0% variants/specs; a near-zero
            # entry with no real change is noise, so require a popularity floor OR a
            # nonzero rounded change.
            if (feed in ITEM_SUB_FEEDS and n["popularity"] < ITEM_SUB_MIN_POP
                    and round(delta, 2) == 0):
                continue

            # Tier-mode feeds (spec/dungeon/buff) always render (current tier badge),
            # so they are never gated on a numeric delta; selection prefers tier
            # changers, then fills with the current top entities by score. Every other
            # feed still needs real movement to earn a slot (the META comp is exempt).
            if (not tier_mode and not is_meta_entry
                    and abs(delta) < TREND_MIN_DELTA and not changed):
                continue

            entry = _resolve_entry(feed, ek, n["label"], lookups)
            # The bar is icon-only — never show a raw name/id. Drop anything we can't
            # render as at least one real icon (single or cluster) or an ilvl variant
            # badge (item_variant renders a text badge instead of an icon).
            cluster = entry.get("icons") or []
            if (not entry.get("icon") and not entry.get("variant_label")
                    and not any(c.get("icon") for c in cluster)):
                continue

            if tier_mode:
                # rank tier changers first, then by current score (higher = closer to
                # #1). popularity is "% behind #1", so score_norm = 1 - behind%/100.
                mag = (2.0 if changed else 0.0) + max(0.0, 1.0 - n["popularity"] / 100.0)
            else:
                mag = abs(delta) + (2.0 if (changed and tiered) else 0.0)
            # Guarantee the META comp leads its feed so the badge is always visible.
            if is_meta_entry:
                mag += 100.0

            entry.update({
                "feed": feed,
                # tier: current tier badge only (spec/dungeon/buff). pct: "% behind
                # #1" / share %, arrow and delta (everything else, incl. sim and the
                # dungeon lusted pull, which shows its lust % + delta next to the mob
                # portrait cluster like the other trends).
                "mode": "tier" if tier_mode else "pct",
                "value": round(n["popularity"], 2),
                "delta": round(delta, 2),
                "direction": "up" if delta > TREND_MIN_DELTA else ("down" if delta < -TREND_MIN_DELTA else "flat"),
                "moved": moved,
                "is_new": p is None,
                "tier_now": tier_now,
                "tier_prev": tier_prev,
                "tier_changed": changed if tiered else False,
                "rank_changed": changed if not tiered else False,
                # comps bar META badge: the current rank-1 high-key family.
                "is_meta": is_meta_entry,
                "_mag": mag,
            })
            movers.append(entry)

    # Balanced selection: round-robin across feeds so no single feed monopolises the
    # bar (the spec page carries ~10 feeds and talents used to crowd out missives /
    # crafted). Each feed contributes its biggest movers first; feeds lead in order of
    # their strongest mover. Single-feed pages collapse to a plain magnitude sort.
    by_feed = {}
    for e in movers:
        by_feed.setdefault(e["feed"], []).append(e)
    for lst in by_feed.values():
        lst.sort(key=lambda e: e["_mag"], reverse=True)
    feed_order = sorted(by_feed, key=lambda f: by_feed[f][0]["_mag"], reverse=True)
    top = []
    while len(top) < limit and any(by_feed[f] for f in feed_order):
        for f in feed_order:
            if by_feed[f]:
                top.append(by_feed[f].pop(0))
                if len(top) >= limit:
                    break
    for e in top:
        e.pop("_mag", None)
    return top


_LOOKUP_DIR = os.environ.get("MYTHI_LOOKUP_DIR", "data/static")
_GLOBAL_TRENDS_CACHE = None

# Build-local "current live" trends, written by snapshotTrends every build and
# read here as the fresh "now" side of the diff. Deliberately NOT in the DB — the
# DB only holds the weekly baselines. Same working dir for the snapshot step and
# the generators, so a relative path is fine.
TRENDS_LIVE_PATH = os.environ.get("TRENDS_LIVE_PATH", os.path.join("assets", "json", "trends_live.json"))
_LIVE_TRENDS_CACHE = _GLOBAL_TRENDS_UNSET = object()


def _load_live_trends():
    """Load {week_id, records} written by snapshotTrends this build. Cached; None
    (bar hides) when the file is absent — e.g. the snapshot step didn't run."""
    global _LIVE_TRENDS_CACHE
    if _LIVE_TRENDS_CACHE is not _GLOBAL_TRENDS_UNSET:
        return _LIVE_TRENDS_CACHE
    try:
        with open(TRENDS_LIVE_PATH, encoding="utf-8") as fh:
            _LIVE_TRENDS_CACHE = json.load(fh)
    except (OSError, ValueError) as exc:
        print(f"[trends] no live snapshot at {TRENDS_LIVE_PATH}, hiding bar: {exc}")
        _LIVE_TRENDS_CACHE = None
    return _LIVE_TRENDS_CACHE


def _load_lookup(name):
    with open(os.path.join(_LOOKUP_DIR, name), encoding="utf-8") as fh:
        return json.load(fh)


def build_global_trends():
    """Global spec + dungeon trends for the shared site-wide bar — the feed used
    by pages that don't have their own contextual trends (dashboard, routes,
    comps, items, tierlist, ...). Self-contained: it loads the lookups it needs
    and opens its own pooled connection, so a generator only has to pass
    ``trends=build_global_trends()`` to its template. Cached per process (each
    generator builds many pages from one snapshot). Returns [] — so the bar just
    hides — if the DB/pool isn't available in this particular generator."""
    global _GLOBAL_TRENDS_CACHE
    if _GLOBAL_TRENDS_CACHE is not None:
        return _GLOBAL_TRENDS_CACHE
    try:
        group_buffs = _load_lookup("groupbuffs.json")
        lookups = {
            "specs": _load_lookup("specs.json"),
            "classes": _load_lookup("classes.json"),
            "dungeons": _load_lookup("dungeons.json"),
            "buffs": {b.get("id"): b for b in group_buffs},
        }
        conn = databaseConnector.get_connection()
        try:
            cursor = conn.cursor()
            databaseConnector.configure_read_session(conn, cursor)
            result = build_trends(conn, cursor, trend_feeds_for_index(), lookups)
        finally:
            conn.close()
    except Exception as exc:  # pool not initialised / DB unreachable in this step
        print(f"[trends] global trends unavailable, hiding bar: {exc}")
        result = []
    _GLOBAL_TRENDS_CACHE = result
    return result


def generateSpecNav(spec_lookup, class_lookup):
    # Build a dict mapping role names to lists of specs
    spec_nav = {role_name: [] for role_name in ROLE_FOLDERS.values()}

    for sid, sdata in spec_lookup.items():
        role_key = str(sdata.get("role", 2))
        role_name = ROLE_FOLDERS.get(role_key, "Other")
        class_data = class_lookup.get(str(sdata.get("classID", "")), {})
        filename = f"{sdata['name']}_{class_data.get('name')}"
        spec_nav[role_name].append(
            {
                "name": f"{sdata['name']} {class_data.get('name')}",
                "url": f"/classes/{role_name}/{filename}",
                "icon": sdata.get("SpellIconFileId"),
                "class": class_data.get("name", "Unknown").replace(" ", ""),
            }
        )

    # Optionally sort each list by name:
    for lst in spec_nav.values():
        lst.sort(key=lambda x: x["name"])

    return spec_nav


# Warcraft Logs aggregates (aggregated_wcl_*), shared by the dungeon and spec pages.
# Bin widths and caps mirror wclPullBuilder.py. A capped top bin holds everything past the cap.
WCL_BIN_WIDTH = {"first": 1, "recast": 1, "fight": 5, "lust": 5, "death": 1}
WCL_BIN_CAP = {"first": 120, "recast": 120, "fight": 600, "lust": 600, "death": 30}
WCL_DEADLY_PRIOR_PULLS = 25
WCL_FIRST_CAST_MIN_SAMPLES = 20
WCL_RECAST_MIN_SAMPLES = 30
WCL_RECAST_MAX_CAPPED_SHARE = 0.4
WCL_RECAST_MODE_WINDOW_S = 2
WCL_RECAST_MODE_MIN_SHARE = 0.25
WCL_STRIP_CUT_PERCENTILE = 0.9
WCL_ON_DEATH_MIN_SAMPLES = 20
WCL_ON_DEATH_WINDOW_S = 2
WCL_ON_DEATH_WINDOW_MAX_END_S = 10
WCL_ON_DEATH_MIN_SHARE = 0.8
WCL_ON_DEATH_MAX_RECAST_SHARE = 0.05
WCL_ON_PULL_MAX_S = 1
# Boss timeline: two peaks stay separate casts when the dip between them falls to this share of the lower one.
WCL_CAST_VALLEY_RATIO = 0.5
WCL_CAST_MIN_SAMPLES = 10
WCL_CAST_MIN_REACH = 0.25
WCL_CAST_MAX_SPREAD_S = 30
WCL_CAST_MIN_KEPT_SHARE = 0.5
WCL_CAST_NOISY_MIN_WINDOWS = 3


def wcl_log_url(report_code, fight_id, pull_start_ms, pull_end_ms, wcl_pull_id=None):
    """Warcraft Logs report link opened on the pull, by its WCL pull id when the row has one (rows
    collected before the id was stored fall back to the pull window)."""
    if wcl_pull_id is not None:
        return (f"https://www.warcraftlogs.com/reports/{report_code}?fight={fight_id}"
                f"&type=summary&pull={wcl_pull_id}")
    return (f"https://www.warcraftlogs.com/reports/{report_code}?fight={fight_id}"
            f"&type=summary&start={pull_start_ms}&end={pull_end_ms}")


def wcl_example_url(family_key, row):
    """Link of an aggregated_wcl_example_log row. Only boss pulls match a WCL pull one to one: WCL
    merges chained trash pulls, so a trash example opens the time window of our own pull."""
    pull_id = row['wcl_pull_id'] if family_key.startswith('b:') else None
    return wcl_log_url(row['report_code'], row['fight_id'], row['pull_start_ms'], row['pull_end_ms'], pull_id)


def wcl_pull_npcs(pull_key):
    """[(npc id str, count)] of a 'npc_id:count,...' pull signature."""
    return [(tok.split(":")[0], int(tok.split(":")[1])) for tok in str(pull_key or "").split(",") if ":" in tok]


def wcl_deadly_score(deaths, pulls, mean_deaths_per_pull):
    """Deaths per pull shrunk toward the dungeon mean, so a rarely logged pull cannot top a ranking."""
    return (deaths + WCL_DEADLY_PRIOR_PULLS * mean_deaths_per_pull) / (pulls + WCL_DEADLY_PRIOR_PULLS)


def wcl_clock(seconds):
    """m:ss of a non-negative number of seconds."""
    whole = int(round(seconds))
    return f"{whole // 60}:{whole % 60:02d}"


def wcl_estimate_bins(bins, kind):
    """{bin: n} usable for an estimate: no negative bins and no capped top bin."""
    return {b: n for b, n in bins.items() if 0 <= b < WCL_BIN_CAP[kind] and n > 0}


def wcl_percentile(bins, q):
    """The lowest bin holding the q share of the weight of {bin: n}, None when empty."""
    total = sum(bins.values())
    seen = 0
    for b in sorted(bins):
        seen += bins[b]
        if total and seen >= q * total:
            return b
    return None


def wcl_first_cast(bins):
    """{p25, p50, p75, n, on_pull} of a spell's first cast in whole seconds, None under the sample floor."""
    usable = wcl_estimate_bins(bins, "first")
    n = sum(usable.values())
    if n < WCL_FIRST_CAST_MIN_SAMPLES:
        return None
    p50 = wcl_percentile(usable, 0.5)
    return {"p25": wcl_percentile(usable, 0.25), "p50": p50, "p75": wcl_percentile(usable, 0.75), "n": n,
            "on_pull": p50 < WCL_ON_PULL_MAX_S}


def wcl_recast(bins):
    """Seconds between casts when the logs show a reliable cooldown, otherwise None."""
    samples = sum(n for b, n in bins.items() if b >= 0)
    usable = wcl_estimate_bins(bins, "recast")
    if samples < WCL_RECAST_MIN_SAMPLES or not usable:
        return None
    if bins.get(WCL_BIN_CAP["recast"], 0) / samples > WCL_RECAST_MAX_CAPPED_SHARE:
        return None
    smooth = {b: sum(usable.get(x, 0) for x in (b - 1, b, b + 1))
              for b in range(min(usable), max(usable) + 1)}
    mode = max(sorted(smooth), key=smooth.get)
    near = sum(n for b, n in usable.items() if abs(b - mode) <= WCL_RECAST_MODE_WINDOW_S)
    if near / sum(usable.values()) < WCL_RECAST_MODE_MIN_SHARE:
        return None
    return mode


def wcl_cast_on_death(timing):
    """True when a spell of {kind: {bin: n}} is cast once, at a steady moment before its caster dies.
    Death bins count seconds before death. A spell cast only after death has death bin 0 and no first
    samples, so an absent recast always passes."""
    deaths = {b: n for b, n in timing.get("death", {}).items() if b >= 0}
    samples = sum(deaths.values())
    if samples < WCL_ON_DEATH_MIN_SAMPLES:
        return False
    densest = max(sum(deaths.get(b + i, 0) for i in range(WCL_ON_DEATH_WINDOW_S))
                  for b in range(WCL_ON_DEATH_WINDOW_MAX_END_S + 1))
    recasts = sum(timing.get("recast", {}).values())
    return (densest / samples >= WCL_ON_DEATH_MIN_SHARE
            and (not recasts or recasts < WCL_ON_DEATH_MAX_RECAST_SHARE * sum(timing.get("first", {}).values())))


def _wcl_cast_windows(usable):
    """Splits {bin: n} fight bins into one {bin: n} window per clear peak of the smoothed counts."""
    width = WCL_BIN_WIDTH["fight"]
    grid = range(min(usable), max(usable) + width, width)
    smooth = {b: (usable.get(b - width, 0) + 2 * usable.get(b, 0) + usable.get(b + width, 0)) / 4 for b in grid}
    peaks = []
    for b in grid:
        if smooth[b] > smooth.get(b - width, 0) and smooth[b] >= smooth.get(b + width, 0):
            if peaks:
                dip = min(smooth[x] for x in range(peaks[-1], b + width, width))
                if dip > WCL_CAST_VALLEY_RATIO * min(smooth[peaks[-1]], smooth[b]):
                    peaks[-1] = max(peaks[-1], b, key=smooth.get)
                    continue
            peaks.append(b)
    edges = [min(range(a, b + width, width), key=smooth.get) for a, b in zip(peaks, peaks[1:])]
    windows = [{} for _ in peaks]
    for b, n in usable.items():
        windows[sum(b > edge for edge in edges)][b] = n
    return windows


def wcl_cast_occurrences(bins, pulls):
    """The scripted casts of one spell from its fight bins: {casts, varies}. Each cast has its typical
    time, usual range (low, high), samples and reach (share of pulls getting there). varies means the
    timing has no clear peaks, so no single casts should be drawn."""
    usable = wcl_estimate_bins(bins, "fight")
    total = sum(usable.values())
    if total < WCL_CAST_MIN_SAMPLES or not pulls:
        return {"casts": [], "varies": False}
    width = WCL_BIN_WIDTH["fight"]
    found = []
    for window in _wcl_cast_windows(usable):
        samples = sum(window.values())
        found.append({"time": sum((b + width / 2) * n for b, n in window.items()) / samples,
                      "low": wcl_percentile(window, 0.25), "high": wcl_percentile(window, 0.75) + width,
                      "samples": samples, "reach": min(1.0, samples / pulls)})
    casts = [c for c in found if c["reach"] >= WCL_CAST_MIN_REACH]
    too_wide = any(c["high"] - c["low"] > WCL_CAST_MAX_SPREAD_S for c in casts)
    scattered = (len(found) >= WCL_CAST_NOISY_MIN_WINDOWS
                 and sum(c["samples"] for c in casts) / total < WCL_CAST_MIN_KEPT_SHARE)
    if too_wide or scattered:
        return {"casts": [], "varies": True}
    return {"casts": casts, "varies": False}


def wcl_strip_cut(fight_bins):
    """Shared time axis end (seconds) of several spells' {bin: n} fight bins, at their pooled p90."""
    pooled = {}
    for bins in fight_bins:
        for b, n in wcl_estimate_bins(bins, "fight").items():
            pooled[b] = pooled.get(b, 0) + n
    cut = wcl_percentile(pooled, WCL_STRIP_CUT_PERCENTILE)
    return None if cut is None else cut + WCL_BIN_WIDTH["fight"]


WCL_MELEE_SPELL_ID = 1
WCL_BOSS_MIN_PULLS = 10
WCL_ENEMY_SPELL_MIN_CASTS = 30
WCL_CHART_TICK_S = 30
# Icon opacity of a cast almost no pull reaches. It rises to 1 for a cast every pull reaches.
WCL_CAST_MIN_ALPHA = 0.45
WCL_COOLDOWN_CATEGORIES = ("defensive", "offensive", "utility", "healing", "other")


def wcl_cooldown_category(name, spec_id, categories):
    """A player cooldown's category for one spec, None when player_cooldown_categories.json does not
    list it. A value is a category, or {"default": category, "<spec_id>": category}."""
    value = categories.get(name)
    if isinstance(value, dict):
        value = value.get(str(spec_id), value.get("default"))
    return value if value in WCL_COOLDOWN_CATEGORIES else None


def wcl_spell_view(spell_id, dungeon_spells, skipped):
    """A logged spell as the page shows it, None for one it cannot name (added to skipped)."""
    if int(spell_id) == WCL_MELEE_SPELL_ID:
        return {"id": None, "name": "Melee", "icon": None}
    spell = dungeon_spells.get(str(spell_id))
    if not spell:
        skipped.add(int(spell_id))
        return None
    return {"id": str(spell_id), "name": spell.get("name"), "icon": spell.get("icon")}


def wcl_boss_encounters(pull_rows, dungeon_bosses):
    """{journal boss index: {encounter, pulls}} from the boss npcs in each encounter's pull signatures."""
    boss_index_of = {str(n): i for i, b in enumerate(dungeon_bosses) for n in b["npc_ids"]}
    votes, pulls = {}, {}
    for r in pull_rows:
        encounter = int(r["encounter_id"])
        if encounter:
            pulls[encounter] = pulls.get(encounter, 0) + int(r["pulls"])
            for npc, _count in wcl_pull_npcs(r["pull_key"]):
                if npc in boss_index_of:
                    tally = votes.setdefault(encounter, {})
                    tally[boss_index_of[npc]] = tally.get(boss_index_of[npc], 0) + int(r["pulls"])
    found = {}
    for encounter, tally in votes.items():
        idx = max(sorted(tally), key=tally.get)
        if idx not in found or pulls[encounter] > found[idx]["pulls"]:
            found[idx] = {"encounter": encounter, "pulls": pulls[encounter]}
    return found


def wcl_boss_spells(encounter, boss_npc_ids, spell_rows, timing_rows, dungeon_spells, skipped):
    """Logged casts and timing bins of one boss's own spells. Only the boss npcs count: trash pulled
    into the fight logs under the same encounter id."""
    npc_ids = {int(n) for n in boss_npc_ids}

    def is_boss_spell(r):
        return (int(r["encounter_id"]) == encounter and int(r["npc_id"]) in npc_ids
                and int(r["spell_id"]) != WCL_MELEE_SPELL_ID)

    casts, timing = Counter(), defaultdict(lambda: defaultdict(Counter))
    for r in filter(is_boss_spell, spell_rows):
        casts[str(r["spell_id"])] += int(r["casts"])
    for r in filter(is_boss_spell, timing_rows):
        timing[str(r["spell_id"])][r["kind"]][int(r["bin"])] += int(r["n"])
    on_death = {sid for sid in casts if wcl_cast_on_death(timing[sid])}
    logged = [sid for sid, n in casts.items() if (n >= WCL_ENEMY_SPELL_MIN_CASTS or sid in on_death)
              and wcl_spell_view(sid, dungeon_spells, skipped)]
    return {"casts": casts, "timing": timing, "on_death": on_death, "logged": logged}


def wcl_cadence_text(first, recast):
    """The usual rhythm of a spell whose casts drift too far apart to place on the fight timeline."""
    opening = None
    if first:
        opening = "cast on pull" if first["on_pull"] else f"first cast at {first['p50']}s"
    if opening and recast:
        return f"Usually {opening}, then about every {recast}s"
    if opening:
        return f"Usually {opening}"
    if recast:
        return f"Usually cast about every {recast}s"
    return "Cast timing shifts between logged pulls"


def wcl_ability_chart(fight_bins, pulls, dungeon_spells, skipped, cadence=None):
    """Boss timeline chart from {spell id: fight bins}: one row per ability, ordered by its first
    typical cast. A spell without clear peaks gets a band stating its rhythm from cadence, {spell id:
    {first, recast}}, and rows follow the clear ones."""
    cut = wcl_strip_cut(fight_bins.values())
    if not cut:
        return None

    def pct(seconds):
        return round(min(seconds, cut) / cut * 100, 2)

    rows = []
    for sid, bins in fight_bins.items():
        spell = wcl_spell_view(sid, dungeon_spells, skipped)
        found = wcl_cast_occurrences(bins, pulls)
        casts = [c for c in found["casts"] if c["time"] < cut]
        if spell and (casts or found["varies"]):
            known = (cadence or {}).get(sid, {})
            band_text = wcl_cadence_text(known.get("first"), known.get("recast"))
            rows.append({"spell": spell, "first": casts[0]["time"] if casts else None, "casts": [{
                "left": pct(c["time"]), "bar_left": pct(c["low"]), "bar_width": round(pct(c["high"]) - pct(c["low"]), 2),
                "alpha": round(WCL_CAST_MIN_ALPHA + (1 - WCL_CAST_MIN_ALPHA) * c["reach"], 2),
                "tip": f"{spell['name']}: typically at {wcl_clock(c['time'])}, usually {wcl_clock(c['low'])} to "
                       f"{wcl_clock(c['high'])}, reached in {round(c['reach'] * pulls)} of {pulls} logged pulls",
            } for c in casts], "band_text": band_text,
                "band_tip": f"{spell['name']}: {band_text[0].lower()}{band_text[1:]}"})
    if not rows:
        return None
    rows.sort(key=lambda r: (r["first"] is None, r["first"] or 0, r["spell"]["name"] or ""))
    ticks = [{"left": pct(t), "label": wcl_clock(t), "minute": t % 60 == 0}
             for t in range(0, int(cut) + 1, WCL_CHART_TICK_S)]
    return {"seconds": cut, "tick_s": WCL_CHART_TICK_S, "ticks": ticks, "rows": rows}
