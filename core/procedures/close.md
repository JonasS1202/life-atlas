# Procedure: Ready-to-Delete Chat Close Gate (`/atlas-close`)

Final verification, capture, and Git-sync gate before the user closes or deletes a chat.

## Core Principle: Finish Everything Yourself Instead of Throwing `HOLD`

Whenever anything is still missing or unfinished that would block deleting the chat — unfiled facts, lessons, or gotchas;
mechanically fixable `atlas.py check` warnings; unwired `brain/skills/` edits; uncommitted or unpushed changes in `brain/`
or in code repositories edited during this chat — **complete and fix it yourself immediately in the same turn**, re-verify,
and return **`GO`** with a concise summary of what you completed.

Never return `HOLD` out of convenience or as a "Should I commit?" round-trip unless the user explicitly forbade committing
or pushing, or you hit a genuine unresolved blocker.

## 1. Thorough Chat Review & Auto-Apply (Capture-First)

Scan the entire conversation for anything lasting that is still missing or stale (strictly respecting explicit opt-outs /
`do_not_store` and standing exclusions in `brain/howto/`):

- **Facts, numbers, dates, contacts, decisions, preferences, project gotchas:** run
  `python3 -I brain/_atlas/tools/atlas.py where <topic>` *(Windows: `python -I`)* to find and extend the canonical page
  (or `brain/projects/<slug>/README.md`) with `verified: YYYY-MM-DD` / `(Stand: YYYY-MM-DD)` and clean relative links.
- **Open to-dos & deadlines:** file newly discovered tasks into `brain/calendar/README.md` via
  `atlas.py todo add "<text>" [--to YYYY-MM-DD|--to auto]` (check calendar load with `atlas.py calendar` first and respect
  `require_todo_date` or other preferences in `brain/settings.md`).
- **Friction, Correction & Gotcha Audit *(mandatory — apply directly)*:** explicitly scan the chat for:
  1. implicit or explicit user pushbacks or corrections (e.g. *"can't you do that yourself"*, *"find a way"*, *"do it differently"*),
  2. recurring tool, CLI, OS, or environment blockers and verified workarounds,
  3. gotchas or lessons discovered by subagents or swarm workers.
  Apply reusable lessons directly as compact rules in `brain/howto/` or gotchas in `brain/skills/<name>/SKILL.md`. If any
  skill under `brain/skills/` was created or modified, run `atlas.py wire --agent <agent> --execute` for each configured
  agent (check `brain/_atlas/state.json` `wired` entries).
- **Protected Core (Charter §2):** never edit `brain/_atlas/` or the router's core block directly. Log core improvement
  ideas on a backlog/project page (or implement them in the upstream source repository only when working in Atlas Dev mode).

## 2. User-Specific Overlay *(only if `brain/skills/atlas-close/SKILL.md` exists)*

If the user maintains a personal overlay at `brain/skills/atlas-close/SKILL.md`, read it and execute every additional
standing check, sync rule, or repository policy defined there (for example, team/company context mirrors, custom privacy
gates, or stricter task-date rules) in the same turn.

## 3. Verified Brain, Code-Repo & Task Gate *(verify via shell & clean up yourself)*

- **`brain/`:**
  1. Run `python3 -I brain/_atlas/tools/atlas.py check` *(Windows: `python -I`)*. If mechanically fixable warnings appear
     (wikilinks, tag synonyms, project routes), run `atlas.py check --fix` and re-verify `atlas.py check` (`0 error(s)`).
  2. Check `git -C brain status --porcelain` and (if an upstream branch is configured)
     `git -C brain rev-list --count @{u}..HEAD`.
  3. If uncommitted changes or unpushed commits exist: stage cleanly (`git -C brain add -A`), commit with a clear message,
     and push if a remote is configured (on non-fast-forward: `git -C brain pull --rebase` and push again; never `--force`).
- **Code repositories edited in this chat *(if any — close cleanly instead of `HOLD`)*:**
  1. Check `git status --short`, `git diff --stat`, `git remote -v`, and upstream ahead/behind count (if an upstream exists).
  2. Unless the user explicitly said not to commit, commit verified changes cleanly:
     - Verify `.gitignore` and ensure no secrets, `.env` files, or transient build artifacts are staged.
     - If fast build/lint/test checks have not run yet, run them; fix obvious quick issues and re-verify instead of
       immediately throwing `HOLD`.
     - Use a concise, accurate commit message.
  3. **Remote handling by repository type & policy:**
     - **Local-only repository (no remote):** a clean local commit is complete — no `HOLD`; note *"committed locally on
       `<branch>`, no remote"* in the `GO` report.
     - **Owned repository / working branch with remote:** push directly (`git pull --rebase` first if behind; never `--force`).
     - **Public repositories or repositories with explicit `Never miss` gates on their project page:** run every required
       gate (such as privacy audit or full test suite) before pushing; if the project page forbids pushing to a remote or
       branch, commit locally so nothing is lost and state the local commit in the `GO` report.
- **Tasks, Subagents & Non-Blocking Warnings:**
  - Idle subagents, completed tasks, and non-fatal `WARN` notices (e.g. upcoming OAuth token expiry or a brain without a
    remote) are **not** `HOLD` blockers — mention them as a single-line footnote under `GO`.
  - If a background task is still running and about to finish, wait briefly; only return `HOLD` if a job is genuinely stuck
    or still actively running long-term.

## 4. Clear Verdict (compact & unambiguous)

Start your reply with exactly one clear status line (in the user's language, e.g. `GO — safe to delete` / `GO zum Löschen`,
or `HOLD — do not delete yet` / `HOLD — Chat noch nicht löschen`):

- **`GO`** *(default target)* — everything completed, wired, verified (`atlas.py check` = 0 errors), committed, and pushed
  as appropriate. Give a short summary of what was filed/finished, the repository status, and an optional 1-line footnote.
- **`HOLD`** — **only** for genuine blockers you could not resolve safely yourself (failing tests/build after a fix attempt,
  unresolved Git merge conflict, missing push credentials or offline remote after rebase attempt, active unfinished
  background job, or a destructive/irreversible action such as a force-push). List in numbered bullets what was tried and
  what specifically remains.

Always end the turn with `Atlas: <what changed where>` (or `Atlas: nothing new`).
