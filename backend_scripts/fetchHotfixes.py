"""Collect the latest official WoW hotfix notes per current-season dungeon and
per class specialization.

Credential-free static-data collector (no DB, no secrets). It scrapes Blizzard's
official hotfix notes and writes ``data/static/hotfixes.json``, which the dungeon
and spec page generators read directly (same model as ``patches.json``). It runs
as a step of the page build (``buildPages.yml``), not as a standalone workflow,
so ``hotfixes.json`` is regenerated each build and never committed.

Why scraping: there is no structured API for hotfix *narrative* text (wago.tools
only exposes raw DB2 data-table diffs, not readable notes). Discovery is still
JSON-clean, though: the news landing page links every hotfix article by a dated
slug, so we never hardcode an article id. The article body itself is
server-rendered HTML parsed with BeautifulSoup.

Source structure (worldofwarcraft.blizzard.com hotfix living-document):
- ``div.detail`` holds the whole article. Its children are, in document order, a
  date paragraph (text like "September 9, 2026"), then repeating
  ``<p><strong>Category</strong></p>`` headers each followed by a sibling ``<ul>``.
- Under the "Dungeons and Raids" category, each top-level ``<li>`` leads with a
  ``<strong>`` dungeon/raid name and carries a nested ``<ul>`` of bullets; a bullet
  may itself be a ``<li><strong>Boss</strong><ul>...</ul></li>`` subsection.
- Under the "Classes" category, each top-level ``<li>`` leads with a ``<strong>``
  class name and a nested ``<ul>`` whose children are, in document order: a spec
  subsection (``<li><strong>Spec</strong><ul>...</ul></li>``), a "Hero Talents"
  wrapper holding one subsection per hero-talent tree, or a leaf ``<li>`` that is a
  class-wide note not tied to any spec. Spec names collide across classes ("Holy"
  is Paladin and Priest), so matching is scoped to the current class; hero-tree
  names come from ``data/static/talents/<specId>.json`` (``subTrees``) and each
  tree maps to the two specs that share it. Class-wide notes are folded into every
  spec of the class (prefixed with the class name); hero-tree notes are prefixed
  with the tree name.
- Dungeon names match ``data/static/dungeons.json`` ``name.en_US`` verbatim, so we
  match by name and keep only the current-season dungeons (per-dungeon only: raids
  and general Mythic+/system entries are ignored).
- Under the "Items" category the structure is different: a flat ``<ul>`` of prose
  bullets with no per-bullet ``<strong>`` item name, no item id and no item link
  (item names are embedded mid-sentence). We resolve each bullet to a specific item
  by matching its text against the ``equippable-items.json`` name index
  (``load_item_name_index``) and key the notes by item id, exactly like the
  dungeon/spec maps. Matching is conservative (the full item name, bounded by
  non-alphanumerics; short/single-common-word names are skipped) so a note only
  attaches to the item it actually names. A generic slot subsection label
  ("Trinkets", "Weapons") is dropped since the leaf already names the item, while any
  other label is kept as context (``_flatten_item_ul``); "Developers' notes"
  commentary is skipped (``_is_developer_note`` - it only names items in passing, not
  as changes). A bullet that names no known equippable item
  (cosmetics, collision fixes, world objects) matches nothing and is dropped. The
  section is optional (a hotfix with no item changes is normal and yields no item
  notes).

Fails loudly (per repo policy): every HTTP call raises on error, discovery raises
if no hotfix article is found, and parsing raises if no dated category section
is located at all (a markup change surfaces as a failed run, not silently empty
pages). A dungeon or spec legitimately having no hotfixes is a normal empty list,
and any single category may be absent (a fresh post-patch article often has no
"Dungeons and Raids" section yet).
"""

import json
import os
import re
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup

USER_AGENT = "Mythistone-static-collector"
SITE_BASE = "https://worldofwarcraft.blizzard.com/en-us"
NEWS_LANDING_URL = f"{SITE_BASE}/news"

DUNGEONS_JSON = os.path.join("data", "static", "dungeons.json")
SPECS_JSON = os.path.join("data", "static", "specs.json")
CLASSES_JSON = os.path.join("data", "static", "classes.json")
TALENTS_DIR = os.path.join("data", "static", "talents")
EQUIPPABLE_ITEMS_JSON = os.path.join("data", "static", "equippable-items.json")
HOTFIXES_JSON = os.path.join("data", "static", "hotfixes.json")

# Keep at most this many dated entries per dungeon / per spec / per item (newest
# first).
PER_DUNGEON_LIMIT = 8
PER_SPEC_LIMIT = 8
PER_ITEM_LIMIT = 8

# Category header that groups per-instance hotfixes. Matched as a prefix because
# the source occasionally renders it as "Dungeons and Raid" (a stray split node).
DUNGEONS_CATEGORY_PREFIX = "dungeons and raid"
# Category header that groups per-class/spec hotfixes.
CLASSES_CATEGORY_PREFIX = "classes"
# Category header that groups item hotfixes. Unlike the two above, this section is
# a flat, anchorless bullet list: no per-bullet <strong> item name, no item id and
# no item link (item names are embedded mid-sentence). So we resolve each bullet to
# a specific item by matching its text against the equippable-items name index and
# key the notes by item id, exactly like the dungeon/spec maps. Bullets that name no
# known item (cosmetics, collision fixes, world objects) match nothing and are
# dropped.
ITEMS_CATEGORY_PREFIX = "items"

# Item subsection headings that are generic slot/type groupings ("Trinkets", "Weapons").
# The leaf bullet under them already names the specific item, so the label adds nothing
# on an item page and is stripped. Any OTHER subsection label is kept as a "Label:
# bullet" prefix, in case it carries real context (a set or tier name, say). Compared
# normalized (see _normalize_name), trailing ":" already gone from the heading text.
ITEM_GENERIC_SUBSECTION_LABELS = {
    "trinkets", "trinket", "weapons", "weapon", "armor", "rings", "ring",
    "necklaces", "necklace", "neck", "cloaks", "cloak", "back", "wands", "wand",
    "off-hands", "off-hand", "shields", "shield",
}

# An item name must be at least this long to be matched inside a note; below it, a
# name is too generic to be a reliable signal in prose.
ITEM_NAME_MIN_LEN = 5
# A single-word item name ("Bloodfang", "Deathbringer") must clear this higher bar,
# since one common word ("Cloak", "Shield", "Band") would otherwise attach a note to
# an unrelated same-named item. Multi-word names are distinctive enough at
# ITEM_NAME_MIN_LEN.
ITEM_NAME_SINGLE_WORD_MIN_LEN = 10

_MONTHS = (
    "January February March April May June July August September October "
    "November December"
).split()
_DATE_RE = re.compile(
    r"\b(" + "|".join(_MONTHS) + r")\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d{2})\b"
)
# Hotfix article links on the landing page, e.g. /news/24296142/hotfixes-september-9-2026
_HOTFIX_HREF_RE = re.compile(r'href="(/news/\d+/hotfixes[a-z0-9-]*)"', re.I)


def _http_get(url):
    resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=60)
    resp.raise_for_status()
    return resp.text


def _normalize_name(text):
    """Lowercase, straighten curly apostrophes, collapse whitespace for matching."""
    return re.sub(r"\s+", " ", text.replace("’", "'").strip()).casefold()


def _is_matchable_item_name(name_norm):
    """Whether a normalized item name is distinctive enough to match inside prose.

    Short names are too generic; single-word names must clear a higher length bar so
    one common word doesn't attach a note to an unrelated same-named item."""
    if len(name_norm) < ITEM_NAME_MIN_LEN:
        return False
    if " " in name_norm:
        return True
    return len(name_norm) >= ITEM_NAME_SINGLE_WORD_MIN_LEN


def load_item_name_index(path=EQUIPPABLE_ITEMS_JSON):
    """Map every distinctive normalized item name -> sorted list of item ids (str).

    Built from ``equippable-items.json`` (the same catalog the item pages render
    from). Names shared by several items (old + new pieces) map to every id; on the
    item-page side only ids that earn a rendered page show a card, so a legacy
    same-named item never surfaces a stray note. Non-distinctive names are dropped
    (see ``_is_matchable_item_name``) so item hotfix matching stays conservative."""
    with open(path, "r", encoding="utf-8") as f:
        items = json.load(f)
    name_to_ids = {}
    for it in items:
        name = it.get("name")
        iid = it.get("id")
        if not name or iid is None:
            continue
        name_norm = _normalize_name(name)
        if not _is_matchable_item_name(name_norm):
            continue
        name_to_ids.setdefault(name_norm, set()).add(str(iid))
    if not name_to_ids:
        raise RuntimeError(f"No matchable item names found in {path}")
    return {name: sorted(ids) for name, ids in name_to_ids.items()}


def _name_in_note(note_norm, name_norm):
    """True if ``name_norm`` appears in ``note_norm`` bounded by non-alphanumerics,
    so an item name matches whole ("...Preternatural Antivenom trinket...") but never
    embedded inside a longer word/number ("venom" in "antivenom")."""
    start = 0
    n = len(name_norm)
    while True:
        i = note_norm.find(name_norm, start)
        if i < 0:
            return False
        before = note_norm[i - 1] if i > 0 else ""
        after = note_norm[i + n] if i + n < len(note_norm) else ""
        if not before.isalnum() and not after.isalnum():
            return True
        start = i + 1


def match_note_to_item_ids(note, item_name_index):
    """Return the sorted set of item ids (str) whose name is named in ``note``.

    A note may mention more than one item, and a name may resolve to several ids;
    both are kept. Only *maximal* matched names count: a name contained within
    another matched name is dropped, so a note that names "Zatha'tek, Breath of
    Corruption" doesn't also tag the legacy item named "Corruption". A note that
    names no known item returns an empty list and is dropped by the caller."""
    note_norm = _normalize_name(note)
    matched = [name for name in item_name_index if _name_in_note(note_norm, name)]
    ids = set()
    for name in matched:
        # Skip a name that is a substring of a different matched name (the longer,
        # more specific item is the one the note is really about).
        if any(name != other and name in other for other in matched):
            continue
        ids.update(item_name_index[name])
    return sorted(ids)


def _parse_date(text):
    """Return (epoch_ms_utc_midnight, canonical_text) for a date string, or None."""
    m = _DATE_RE.search(text)
    if not m:
        return None
    month, day, year = m.group(1), int(m.group(2)), int(m.group(3))
    dt = datetime(year, _MONTHS.index(month) + 1, day, tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000), f"{month} {day}, {year}"


def load_dungeon_name_map(path=DUNGEONS_JSON):
    """Map normalized en_US dungeon name -> challenge_mode_id (str) for the
    current-season dungeons in ``dungeons.json``."""
    with open(path, "r", encoding="utf-8") as f:
        dungeons = json.load(f)
    name_to_id = {}
    for cm_id, data in dungeons.items():
        name = data.get("name", {}).get("en_US")
        if name:
            name_to_id[_normalize_name(name)] = str(cm_id)
    if not name_to_id:
        raise RuntimeError(f"No dungeon names found in {path}")
    return name_to_id


def discover_latest_article_url(landing_html):
    """Pick the newest hotfix article URL from the news landing page (by the date
    embedded in each hotfix slug). Raises if none are present."""
    candidates = {}  # absolute_url -> date_ms
    for href in _HOTFIX_HREF_RE.findall(landing_html):
        parsed = _parse_date(href.replace("-", " "))
        candidates[f"{SITE_BASE}{href}"] = parsed[0] if parsed else -1
    if not candidates:
        raise RuntimeError(
            "No hotfix article link found on the news landing page "
            f"({NEWS_LANDING_URL}); the page structure may have changed."
        )
    return max(candidates, key=candidates.get)


def _flatten_ul(ul):
    """Flatten a bullet <ul> into note strings. A nested subsection
    (a <li> with its own <ul> under a <strong> label) becomes "Label: bullet"."""
    if ul is None:
        return []
    notes = []
    for li in ul.find_all("li", recursive=False):
        sub = li.find("ul")
        if sub is not None:
            # Subsection: <strong>Label</strong> then leaf bullets (e.g. a boss
            # under a dungeon).
            strong = li.find("strong")
            label = strong.get_text(" ", strip=True) if strong else ""
            for leaf in sub.find_all("li", recursive=False):
                text = leaf.get_text(" ", strip=True)
                if text:
                    notes.append(f"{label}: {text}" if label else text)
        else:
            text = li.get_text(" ", strip=True)
            if text:
                notes.append(text)
    return notes


def _extract_bullets(dungeon_li):
    """Flatten a matched dungeon <li>'s nested bullet list into note strings.
    Boss subsections (nested <ul> under a <strong>) become "Boss: bullet"."""
    return _flatten_ul(dungeon_li.find("ul"))


def _flatten_item_ul(ul):
    """Flatten the anchorless "Items" section like ``_flatten_ul``, but drop a
    subsection label that is a generic slot/type grouping.

    Under a "Trinkets" (or "Weapons", ...) subsection the leaf bullet already names
    the item ("Coiled Fangstone: damage increased by 15%."), so the label is noise
    and stripped; any other label (a set or tier name, say) is kept as
    "Label: bullet" in case it adds real context."""
    if ul is None:
        return []
    notes = []
    for li in ul.find_all("li", recursive=False):
        sub = li.find("ul")
        if sub is not None:
            strong = li.find("strong")
            label = strong.get_text(" ", strip=True) if strong else ""
            keep_label = bool(label) and _normalize_name(label) not in ITEM_GENERIC_SUBSECTION_LABELS
            for leaf in sub.find_all("li", recursive=False):
                text = leaf.get_text(" ", strip=True)
                if text:
                    notes.append(f"{label}: {text}" if keep_label else text)
        else:
            text = li.get_text(" ", strip=True)
            if text:
                notes.append(text)
    return notes


def _is_developer_note(note):
    """Whether a bullet is a "Developers' notes" commentary line rather than an
    actual change. These only discuss/justify changes (often naming items in
    passing), so an item named inside one must not be credited with the note."""
    # Straighten curly apostrophes and the mojibake replacement char the source
    # sometimes emits for one, then drop apostrophes so "Developers'"/"Developer's"
    # both reduce to "developers"/"developer".
    head = note[:40].replace("’", "'").replace("�", "'").replace("'", "")
    head = re.sub(r"\s+", " ", head).strip().casefold()
    return re.match(r"developers? notes?\b", head) is not None


def load_spec_maps(
    specs_path=SPECS_JSON, classes_path=CLASSES_JSON, talents_dir=TALENTS_DIR
):
    """Build the name lookups the "Classes" section is matched against.

    Returns a dict with three normalized-name maps (spec ids are strings, matching
    ``specs.json`` keys and the spec generator's ``str(spec_id)`` lookup):
      - ``classes``: class_norm -> {"name", "key", "spec_ids": [...]}
      - ``specs``: (class_norm, spec_norm) -> spec_id
      - ``herotrees``: (class_norm, tree_norm) -> {"name", "spec_ids": [...]}

    Spec/hero-tree keys are scoped to the class because both name spaces collide
    across classes ("Holy" is Paladin and Priest; "Frostfire" is Fire and Frost
    Mage). Hero-tree names come from each spec's ``talents/<specId>.json`` subTrees.
    """
    with open(specs_path, "r", encoding="utf-8") as f:
        specs = json.load(f)
    with open(classes_path, "r", encoding="utf-8") as f:
        classes = json.load(f)

    class_by_id = {}   # classID (str) -> class entry
    classes_map = {}   # class_norm -> class entry
    for class_id, cdata in classes.items():
        name = cdata.get("name")
        if not name:
            continue
        entry = {"name": name, "key": _normalize_name(name), "spec_ids": []}
        class_by_id[str(class_id)] = entry
        classes_map[entry["key"]] = entry

    spec_map = {}    # (class_norm, spec_norm) -> spec_id
    herotrees = {}   # (class_norm, tree_norm) -> {"name", "spec_ids"}
    for spec_id, sdata in specs.items():
        cls = class_by_id.get(str(sdata.get("classID")))
        if cls is None:
            continue
        spec_id = str(spec_id)
        cls["spec_ids"].append(spec_id)
        spec_name = sdata.get("name")
        if spec_name:
            spec_map[(cls["key"], _normalize_name(spec_name))] = spec_id
        talents_path = os.path.join(talents_dir, f"{spec_id}.json")
        if not os.path.exists(talents_path):
            continue
        with open(talents_path, "r", encoding="utf-8") as f:
            tdata = json.load(f)
        for _tid, tinfo in (tdata.get("subTrees") or {}).items():
            tree_name = tinfo.get("name") if isinstance(tinfo, dict) else None
            if not tree_name:
                continue
            tree = herotrees.setdefault(
                (cls["key"], _normalize_name(tree_name)),
                {"name": tree_name, "spec_ids": []},
            )
            if spec_id not in tree["spec_ids"]:
                tree["spec_ids"].append(spec_id)

    if not spec_map:
        raise RuntimeError(
            f"No spec names found in {specs_path}/{classes_path}"
        )
    return {"classes": classes_map, "specs": spec_map, "herotrees": herotrees}


def _parse_class_li(class_li, class_key, class_entry, spec_maps):
    """Yield ``(spec_ids, note)`` pairs for one class's <li> in document order.

    A leaf bullet is class-wide (folded into every spec of the class, prefixed with
    the class name). A spec subsection yields that spec's bullets unprefixed. A
    hero-tree subsection (directly, or nested under a "Hero Talents" wrapper) yields
    the tree's specs, prefixed with the tree name. Any unrecognized subsection
    heading is kept as a class-wide note prefixed with the heading, so nothing is
    silently dropped.
    """
    inner = class_li.find("ul")
    if inner is None:
        return
    class_name = class_entry["name"]
    class_spec_ids = class_entry["spec_ids"]
    spec_by_name = spec_maps["specs"]
    trees_by_name = spec_maps["herotrees"]

    for li in inner.find_all("li", recursive=False):
        sub = li.find("ul")
        if sub is None:
            text = li.get_text(" ", strip=True)
            if text:
                yield class_spec_ids, f"{class_name}: {text}"
            continue

        strong = li.find("strong")
        heading = strong.get_text(" ", strip=True) if strong else ""
        heading_norm = _normalize_name(heading)

        spec_id = spec_by_name.get((class_key, heading_norm))
        if spec_id is not None:
            for note in _flatten_ul(sub):
                yield [spec_id], note
            continue

        tree = trees_by_name.get((class_key, heading_norm))
        if tree is not None:
            for note in _flatten_ul(sub):
                yield tree["spec_ids"], f"{tree['name']}: {note}"
            continue

        if heading_norm.startswith("hero talents"):
            for tree_li in sub.find_all("li", recursive=False):
                t_strong = tree_li.find("strong")
                t_heading = t_strong.get_text(" ", strip=True) if t_strong else ""
                t_tree = trees_by_name.get((class_key, _normalize_name(t_heading)))
                t_sub = tree_li.find("ul")
                if t_sub is not None:
                    bullets = _flatten_ul(t_sub)
                else:
                    leaf = tree_li.get_text(" ", strip=True)
                    bullets = [leaf] if leaf else []
                if t_tree is not None:
                    for note in bullets:
                        yield t_tree["spec_ids"], f"{t_tree['name']}: {note}"
                else:
                    label = t_heading or class_name
                    for note in bullets:
                        yield class_spec_ids, f"{label}: {note}"
            continue

        # Unrecognized subsection: keep as a class-wide note labeled by its heading.
        label = heading or class_name
        for note in _flatten_ul(sub):
            yield class_spec_ids, f"{label}: {note}"


def _add_note(by_key, key, date_ms, date_text, note):
    """Append one note into ``by_key[key][date_ms]`` (created on first use)."""
    entries = by_key.setdefault(key, {})
    entry = entries.setdefault(date_ms, {"date_text": date_text, "notes": []})
    entry["notes"].append(note)


def _finalize(by_key, limit):
    """Turn a {key: {date_ms: {...}}} accumulator into the JSON list shape:
    {key: [ {date_ts, date_text, notes}, ... ]} newest-first, capped to ``limit``."""
    result = {}
    for key, entries in by_key.items():
        ordered = sorted(entries.items(), key=lambda kv: kv[0], reverse=True)
        result[key] = [
            {"date_ts": date_ms, "date_text": e["date_text"], "notes": e["notes"]}
            for date_ms, e in ordered[:limit]
        ]
    return result


def parse_hotfixes(html, name_to_id, spec_maps, item_name_index):
    """Parse an article's HTML into per-dungeon, per-spec and per-item hotfix maps,
    each shaped {id: [ {date_ts, date_text, notes:[...]}, ... ]} (newest first, capped
    to PER_DUNGEON_LIMIT / PER_SPEC_LIMIT / PER_ITEM_LIMIT). Returns
    ``(per_dungeon, per_spec, per_item)``.

    Dungeon and spec notes key off the section's ``<strong>`` name anchors. The
    anchorless "Items" section is resolved by matching each bullet's text against
    ``item_name_index`` (``load_item_name_index``) and keying by item id; a bullet
    that names no known equippable item is dropped.

    Raises if no dated category section is found at all (markup change). Any single
    category may be missing (a fresh post-patch article often has no "Dungeons and
    Raids" yet) and yields no entries for it."""
    soup = BeautifulSoup(html, "html.parser")
    detail = soup.find("div", class_="detail")
    if detail is None:
        raise RuntimeError("Hotfix article has no <div class='detail'> content container.")

    # dungeon id / spec id / item id -> { date_ms: {"date_text": str, "notes": [...]} }
    by_dungeon = {}
    by_spec = {}
    by_item = {}
    current_date = None
    saw_category = False

    for child in detail.children:
        if getattr(child, "name", None) is None:
            continue
        text = child.get_text(" ", strip=True)
        if not text:
            continue

        if child.name != "p":
            continue

        date = _parse_date(text)
        # A paragraph whose whole text IS the date is a section boundary. The
        # exact-match guard avoids mistaking a body paragraph that merely
        # mentions a date for one.
        if date and text.strip().rstrip(".") == date[1]:
            current_date = date
            continue

        strong = child.find("strong")
        if not strong:
            continue
        heading = strong.get_text(" ", strip=True).casefold()
        ul = child.find_next_sibling("ul")
        if ul is None or current_date is None:
            continue
        date_ms, date_text = current_date
        saw_category = True

        if heading.startswith(DUNGEONS_CATEGORY_PREFIX):
            for li in ul.find_all("li", recursive=False):
                strong_name = li.find("strong")
                if strong_name is None:
                    continue
                key = _normalize_name(strong_name.get_text(" ", strip=True))
                cm_id = name_to_id.get(key)
                if cm_id is None:
                    continue  # raid or non-season dungeon: ignored
                for note in _extract_bullets(li):
                    _add_note(by_dungeon, cm_id, date_ms, date_text, note)

        elif heading.startswith(CLASSES_CATEGORY_PREFIX):
            for class_li in ul.find_all("li", recursive=False):
                strong_name = class_li.find("strong")
                if strong_name is None:
                    continue
                class_key = _normalize_name(strong_name.get_text(" ", strip=True))
                class_entry = spec_maps["classes"].get(class_key)
                if class_entry is None:
                    continue  # unknown class heading
                for spec_ids, note in _parse_class_li(
                    class_li, class_key, class_entry, spec_maps
                ):
                    for spec_id in spec_ids:
                        _add_note(by_spec, spec_id, date_ms, date_text, note)

        elif heading.startswith(ITEMS_CATEGORY_PREFIX):
            # Anchorless bullets (generic slot labels like "Trinkets" dropped, other
            # labels kept): resolve each to the item(s) it names and key by item id. A
            # "Developers' notes" line only mentions items in passing, and a bullet
            # naming no known item (cosmetics, world objects) resolves to nothing;
            # both are dropped.
            for note in _flatten_item_ul(ul):
                if _is_developer_note(note):
                    continue
                for item_id in match_note_to_item_ids(note, item_name_index):
                    _add_note(by_item, item_id, date_ms, date_text, note)

    # A fresh post-patch article may lack any given category, so only a page with
    # no dated category header at all counts as a markup change.
    if not saw_category:
        raise RuntimeError(
            "No dated category section found in the hotfix article; "
            "the page structure may have changed."
        )

    return (
        _finalize(by_dungeon, PER_DUNGEON_LIMIT),
        _finalize(by_spec, PER_SPEC_LIMIT),
        _finalize(by_item, PER_ITEM_LIMIT),
    )


def main():
    name_to_id = load_dungeon_name_map()
    spec_maps = load_spec_maps()
    item_name_index = load_item_name_index()

    print(f"Discovering the latest hotfix article from {NEWS_LANDING_URL} ...")
    article_url = discover_latest_article_url(_http_get(NEWS_LANDING_URL))
    print(f"Latest hotfix article: {article_url}")

    per_dungeon, per_spec, per_item = parse_hotfixes(
        _http_get(article_url), name_to_id, spec_maps, item_name_index
    )
    matched_dungeons = sum(1 for v in per_dungeon.values() if v)
    matched_specs = sum(1 for v in per_spec.values() if v)
    matched_items = sum(1 for v in per_item.values() if v)
    print(
        f"Parsed hotfixes for {matched_dungeons}/{len(name_to_id)} current-season "
        f"dungeons, {matched_specs} specs and {matched_items} items."
    )

    payload = {
        "generated_ts": int(datetime.now(timezone.utc).timestamp() * 1000),
        "source_url": article_url,
        "per_dungeon_limit": PER_DUNGEON_LIMIT,
        "per_spec_limit": PER_SPEC_LIMIT,
        "per_item_limit": PER_ITEM_LIMIT,
        "dungeons": per_dungeon,
        "specs": per_spec,
        "items": per_item,
    }
    # Written last so a fetch/parse failure fails the job without touching the file.
    with open(HOTFIXES_JSON, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    print(f"Wrote {HOTFIXES_JSON}")


if __name__ == "__main__":
    main()
