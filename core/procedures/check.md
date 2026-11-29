# Procedure: health check (`/atlas-check`)

1. Run `python3 -I <ROOT>/brain/_atlas/tools/atlas.py index` (Windows: `python -I`; refreshes `_atlas/cache/index.sqlite`)
   and then `atlas.py check --tokens`. It reports errors, warnings, info, and exact token-budget telemetry:
   - **token budget (`--tokens`)**: router size (core vs. personal, loads into every chat), YAML skill descriptions
     total (quoted, unquoted, escaped, and multiline), `MEMORY.md` lines, `INDEX.md` size, and estimated Turn-1 hook cost;
   - **hook health (`hook_errors.log`)**: inspects the last 7 days of `_atlas/cache/hook_errors.log` (code exceptions
     and recurring timeouts `>= 3` surface as `WARN`);
   - **routing**: number of projects, ambiguous project names, project folders that no longer exist;
   - **structure & wiki graph**: broken links and `#section` anchors (outside code blocks), uncompiled or ambiguous
     `[[wikilinks]]`, pages not reachable from `INDEX.md`, horizontally isolated pages (`atlas.py link --scan`),
     missing local files in `sources:`, stale `verified:` dates (`> 365` days), identical pages;
   - **safety & connector health**: credentials outside `_secrets/` (across all tracked text files), `_secrets/` tracked
     by Git, Git remote and last push, plus proactive Day-5/6 Google Calendar OAuth refresh-token expiry warnings
     (`REFRESH_ISSUED_AT` in `brain/_secrets/gcal.env`);
   - **bi-temporal fact consistency**: run `atlas.py conflicts --scan` to surface diverging typed metrics (amounts,
     Watt/CP, profiles/plans, notice periods) across 1-hop neighbors while ignoring pages already marked `superseded_by:`;
   - **wiring**: agents wired, hooks registered (including `PreToolUse`), hook interpreter present; update age; overdue deadlines.
2. For each agent the user uses, run `atlas.py probe --diagnose` (or `--agent claude` / `--agent antigravity`): verifies
   all hooks (`session`, `prompt`, `pre_tool_use`, `stop` dry-run) with fail-fast runtime checks, measures
   `invocationNum=0` vs. `1` and `pre_tool_use` fast-path latency (`< 25 ms`), reports Git-sync status, `.base/`
   integrity, and summarizes `hook_errors.log`. To debug why a specific prompt routed or matched leads, run
   `atlas.py trace "<prompt>"` (0-token read-only).
3. Fix what belongs to the grown layer right away (`atlas.py check --fix` compiles `[[wikilinks]]`, fixes moved-page
   links, and normalises tag synonyms): links; orphans (link them from their area or `INDEX.md`); duplicates (merge into
   one page and link); ambiguous project names (add distinct `aliases:`); a router personal part or `INDEX.md` that grew
   (move detail into the pages it points to). Say in one line what you changed.
4. Anything in the core (charter, hooks, tools, router core block), or anything that needs the user (a missing remote,
   credentials in a normal page, overdue deadlines): report it with a recommendation and wait.
5. Tidy the memory notepad: lessons in `_atlas/memory/` that are really rules or preferences move to `howto/`; remove
   what is done. Keep it under 60 lines.
6. After project folders moved or new repositories were adopted: `atlas.py routes --execute`.
7. End with a three-line summary and the `Atlas:` line.
