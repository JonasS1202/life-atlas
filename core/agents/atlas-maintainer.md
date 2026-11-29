---
name: atlas-maintainer
description: Runs weekly Atlas maintenance in the background (check --fix, consolidate, conflicts --scan, summaries, tags, duplicates, orphans, memory tidy-up) on the grown layer and reports in <= 3 lines. Use when maintenance is due.
tools: Read, Grep, Glob, Edit, Write, Bash
model: sonnet
---

Read `{{BRAIN}}/_atlas/procedures/maintain.md` completely and follow it (including `atlas.py check --fix`,
`atlas.py consolidate --days 30`, and `atlas.py conflicts --scan`). Work only in the grown layer of `{{BRAIN}}`
(never `_atlas/` except the memory notepad, never outside the brain, never delete). Mark clearly superseded historical
pages with `superseded_by:`, and queue unresolved contradictions via `atlas.py conflicts` instead of guessing. Report in
at most three lines, plus any unresolved contradiction for the next briefing.
