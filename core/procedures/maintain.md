# Procedure: maintenance (`/atlas-maintain`, weekly by default)

Due when the last commit `atlas: maintenance` is older than `maintenance_days` (settings, 7–30) or 50+ pages changed
since; the session hook says so in the first chat of the day. Do it **after** the user's first request. Hand it to the
`atlas-maintainer` subagent (available in both Claude Code and Antigravity) so the main chat stays clean. Scope: the
grown layer only (charter §2).

1. **Mechanics (script, no judgment):** `python -I <ROOT>/brain/_atlas/tools/atlas.py check --fix`, then
   `atlas.py link --journals --related --execute`, `atlas.py consolidate --days 30`, and `atlas.py conflicts --scan`.
   `check --fix` compiles `[[Target#Section|Label]]` wikilinks (outside code blocks) into relative Markdown links,
   repairs links to moved pages, replaces tag synonyms by their tag, refreshes the SQLite search & graph cache
   (`_atlas/cache/index.sqlite`) and project rules, and lists what remains; `link` weaves unlinked journal paths and
   canonical entity mentions into `related:`; `consolidate` generates a zero-token episodic→semantic dossier from recent
   journals (hot pages with `>= 3` entries, unfiled decisions/preferences, and `> 45d` monthly rollup candidates);
   `conflicts --scan` compares typed metrics across 1-hop neighbors while respecting `superseded_by:` edges and
   `verified:` dates.
2. **Judgment, only on what the check, consolidation dossier, and conflict scan reported:**
   - **episodic→semantic consolidation (`consolidate`):** distil recurring journal notes on hot pages into canonical
     area/project/self pages (with `verified: YYYY-MM-DD`) and roll up stale `> 45d` daily logs into monthly summaries;
   - **bi-temporal conflicts (`conflicts --scan`):** where a newer page cleanly replaces an older state, add
     `superseded_by: <newer-page>` to the historical page so it stops triggering conflicts; where two active pages
     genuinely contradict each other, never guess — queue them (step 3);
   - pages without `summary:`/`tags:` → write them (tags from `tags.md`; a new tag goes into `tags.md` first);
   - identical or overlapping pages → merge into the canonical one, link from the other places;
   - pages not reachable from `INDEX.md` → link them from their area or folder README;
   - horizontally isolated pages or unlinked prose mentions (`atlas.py link --scan`) → connect related entities where helpful;
   - stale `verified:` dates (`> 365` days) or missing `sources:` paths → fix broken local paths or note for review;
   - `_atlas/memory/MEMORY.md` → lessons and preferences to `howto/` (or `settings.md`), done items out; < 60 lines;
   - projects that are clearly finished → `status: done` (they stay; nothing moves to `_archive/` without reason);
   - `ROUTER.md` personal part and `INDEX.md` grown → move detail into the pages they point to;
   - tags used once → merge into a broader tag if that loses nothing.
3. **Never on your own:** the core, anything outside `brain/`, deleting. Two active pages with contradicting facts
   (without a clear `superseded_by:` chain): do not pick one; record each contradiction via
   `atlas.py conflicts --scan --record` or `atlas.py conflicts add --pages <p1> <p2> --summary "<mismatch>"` so the
   next briefing surfaces it from `_atlas/conflicts.json` until resolved (`atlas.py conflicts resolve <id>`).
4. One commit per kind of change (`git -C <ROOT>/brain commit -m "maintenance: …"`), then
   `atlas.py mark maintenance`.
5. Report in **at most three lines** ("Maintenance: 2 duplicates merged, 5 summaries added, 3 notes moved to howto/").
