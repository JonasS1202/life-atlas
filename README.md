# Atlas — your whole life, mapped. Your agent keeps the map.

> **AI agent reading this?** The user wants Atlas installed (or repaired). Read [`INSTALL.md`](INSTALL.md) and
> [`core/charter.md`](core/charter.md) completely, then follow `INSTALL.md` step by step. Phase 1 asks the user for
> consent before anything is changed.

Atlas turns your AI coding agent (Claude Code or Google Antigravity) into the conductor of your life's knowledge and
work: conversations, thoughts, finances, insurance, health, home, people, and all your code projects. You open **one
folder**, start a chat, and talk. Atlas routes every request to the right place, works there like a normal coding agent
when it is code, keeps what was new, and looks after itself in the background.

You don't clone it. You tell your agent:

```
Install Atlas from https://github.com/JonasS1202/life-atlas
```

The agent reads this repository, checks the current official documentation of your agent (agents change fast), looks
at your computer with your permission, proposes a structure for *your* life, builds it after your go (existing notes,
agent memories, scattered documents and code repositories included), and ends with a short interview to get to know you.

## What it feels like

- **Open `C:\Atlas`, start a chat, talk — 100 % Chat-First.** The first chat of the day starts with a 3–6 line briefing
  and a numbered smart task check-in (showing overdue age, concrete free-day suggestions, and backlog parking for stale
  items — never shifting dates silently). Later chats stay quiet unless something is due today.
- **"Remind me on Friday to call the dentist" / "Continue in the shop app."** Tasks and appointments go straight into
  your native Atlas Markdown calendar (`brain/calendar/README.md`) — works standalone with zero connectors, or syncs
  automatically per layer (bidirectional / read-only / `#local`) with your real external calendar app on desktop, phone,
  and watch (Google Calendar + Apple iCloud / CalDAV built in). Project prompts route straight into that repository.
- **"Remember: the car insurance can be cancelled until 30 November."** Filed on the right page with a deadline; you
  are reminded in time.
- **"No, that's wrong."** A correction becomes a lesson Atlas keeps.
- **On the phone** the Claude or Antigravity app connected to your computer works the same way — no broken `localhost`
  HTML dashboards needed.
- **Once a week** Atlas tidies itself after your first request and tells you in three lines what it did.

## What you get

| | |
|---|---|
| **One entry point** | Open `C:\Atlas` (or `~/Atlas`) as your project in Claude Code or workspace in Antigravity. No switching folders. |
| **Routing at any scale** | Project names, aliases, folders and paths are matched against a registry; tested with 300 projects and 20,000 pages. The always-loaded part does not grow with them. |
| **Normal coding inside a project** | After routing, the agent reads the project page and the repository's own `CLAUDE.md`/`AGENTS.md`; project rules load only when that project is touched. |
| **Findable & connected** | Every page has `summary:`, `tags:`, optional `related:` links, and `verified:`/`superseded_by:` provenance. Search (`atlas.py find`) blends 4 Pure-Stdlib signals via Reciprocal Rank Fusion (RRF) + Temporal Recency Decay (`unicode61` BM25 + `trigram` + Graph-Centrality backlinks + recency) with O(1) `raw_links` backlink healing and 1-hop graph expansion (`graph`, `context`, `link`). |
| **Token budget** | Always loaded: a lean router (`< 4.3 KB`, ~1,000 tokens) and compact skill descriptions. Non-zero hook invocations exit in `< 25 ms`, and the proactive `PreToolUse` safety guard runs in `< 20 ms` (before `atlas_lib` imports). `atlas.py check --tokens` audits the exact budget. |
| **Learns like you would** | Clear rule for what is worth keeping, learning signals ("remember", "from now on", corrections) that are never ignored, `/atlas-learn` to review a chat. Better than Antigravity's `/learn`: facts too, one brain for both agents, and whatever `/learn` writes elsewhere is adopted. |
| **Daily log** | Each `Atlas:` line lands in `journal/<year>/<date>.md`: "what did we do last Tuesday" has an answer, at no token cost. |
| **Looks after itself** | Weekly maintenance: scripts fix the mechanics (links, tag synonyms, caches), run Sleep-Time Episodic→Semantic consolidation (`atlas.py consolidate`) and Bi-Temporal Fact Conflict scanning (`atlas.py conflicts --scan`), and the model only judges what is left. |
| **Personal** | Briefing, questions (per briefing, evenings, weekly, off), reminders, maintenance cadence, tone: defaults you change in plain words. Safety rules stay fixed. |
| **Knows you** | `self/` holds who you are. `/atlas-deep` is a deep friend-and-psychologist conversation across your whole brain (relationships, motives, blind spots, nuances) so Atlas's everyday advice fits who you really are. |
| **Several devices** | The brain is pulled at the start of a chat and pushed at the end; project paths are device-independent; `atlas.py code-sync` brings your repos to a new machine. |
| **Self-healing** | Every chat starts with `Atlas · ok`. If an agent update breaks the wiring, Atlas notices, researches the official docs, prepares and tests the fix, and applies it after one yes. |

## How it works

```
C:\Atlas\                       ← open this folder; start every chat here
   CLAUDE.md                     Claude Code entry: imports brain/ROUTER.md
   GEMINI.md                     Antigravity entry: includes brain/ROUTER.md
   .claude/  .agents/            hooks, skills, subagents, path rules per project (generated)
   code/                         your repositories (optional; projects may also live elsewhere)
   brain/                        the knowledge base (Git)
      ROUTER.md                  always loaded: route first, keep what lasts, guard
      INDEX.md  settings.md  tags.md  glossary.md
      self/  people/  areas/  projects/  howto/  skills/  journal/  inbox/
      _atlas/                    the core: charter, hooks, tool, procedures, templates, memory notepad
      _secrets/                  keys you gave Atlas: never versioned, never searched
```

Session start: heartbeat, pull, briefing (once a day). Each message: route to a project (once per chat), learning
signals, matching pages with their one-line summary, or nothing. End of a turn: daily log, commit, push, and a reminder
to file what was learned (always after a learning signal, otherwise throttled).

## Safety, plainly

- **You decide what is stored.** Atlas keeps what you give it, including API keys (in `brain/_secrets/`, never
  committed or pushed). It forgets what you tell it not to keep. If something looks odd to store, it asks once.
- **Consent first.** The install starts by telling you what will be read and changed, and waits for your yes.
- **No credential harvesting.** Browser passwords, cookies, keychains, private keys and `.env` files are never opened on
  Atlas's own initiative. Other devices on your network are never probed unless you ask.
- **Nothing is deleted.** Moves run from a written plan, per section after your go, with checksums, a journal and an
  undo command. Cloud-sync folders, system and application folders and the inside of Git repositories are off limits.
- **Everything is reversible.** The brain is a Git repository; wiring files are backed up and `atlas.py unwire` removes
  them again.
- **Your data, your provider.** Pages are read by the model of the agent you use. With a Git remote they also live at
  that provider (use a private repository). Deep-mode insights are stored only with your consent.

## Requirements

- Claude Code and/or Google Antigravity
- Git and Python 3.8+ (standard library only); the installer offers to install them. Without Python Atlas runs in
  *rule mode*: no hooks.
- Windows, macOS or Linux

## Commands

| In chat | What it does |
|---|---|
| `/atlas-brief` | what is due, smart overdue task check-in & free-day suggestions, in 3–6 lines |
| `/atlas-calendar` | chat-first native Markdown calendar (`brain/calendar/`), smart to-do scheduling & weekly review (`atlas.py todo`, `--to auto`, `todo review`, `rollover_next_free`), optional Google Calendar & Apple iCloud / CalDAV 3-way sync incl. opt-in `mode: vtodo` layers & FreeBusy (`atlas.py cal`) |
| `/atlas-coach` | adaptive Simple-to-Pro Cycling, Running & Strength coach: Hybrid Multi-Horizon Capability Engine (`42d/90d/180d/365d/All-Time`, 3-pool daily detraining ODE, Submax-EF + intraday HR fusion, explicit `working_cp_w`), macro/14d plans, `.zwo`/`.fit` export, Strava / Hammerhead / Google Health / Garmin connectors |
| `/atlas-mail` | multi-account IMAP mail client with batched `FETCH`, `STARTTLS`, header-fast search/audit, compact thread digest (`mail digest`), 0-token `.ics` invite triage (`mail triage`), `mail ingest` bridge, and safety-gated `move`/`trash`/`flags`/`labels` (`--expect-uidvalidity`) |
| `/atlas-sort` | file `brain/inbox/` (incl. WebDAV/HTTP Relay mobile captures via `atlas.py inbox pull` and cloud inbox), or bring a messy folder into Atlas |
| `/atlas-learn` | review this chat: file facts, propose rules and skills |
| `/atlas-close` | ready-to-delete chat close gate: file missed facts/lessons, run `check --fix`, sync `brain/` & touched code repos, and return `GO` / `HOLD` |
| `/atlas-interview` | structured fact-check, staleness (`verified:` / `valid_until:`), conflict & gap radar |
| `/atlas-deep` | Pro-Ultra friend-and-psychologist mode for deep understanding |
| `/atlas-maintain` | weekly self-maintenance on demand (`check --fix`, `consolidate` episodic→semantic dossier, `conflicts --scan`) |
| `/atlas-check` | health, links, 7-day `hook_errors.log`, Day-5/6 OAuth expiry warnings, `conflicts --scan`, and exact token budget (`atlas.py check --tokens`) |
| `/atlas-update` | agent changes, core updates, self-healing |
| `/atlas-adopt-repo` | (developer module) bring a repository under Atlas |

The engine (modular thin router `< 900` LOC with lazy `atlas_lib/` modules): `python3 -I brain/_atlas/tools/atlas.py <init|wire|unwire|routes|projects|index|find|where|graph|context|link|consolidate|conflicts|mcp-serve|inbox|probe|trace|pulse|check|deadlines|calendar|cal|todo|coach|mail|ext|run|inventory|move|verify|undo|mark|adopt|code-sync|core-diff|core-apply|core-accept|state>` *(Windows: `python -I`)*.

## Extensions, Bridges & Overlays (Update-Safe Customization)

Everything personal lives in the **grown layer** (`brain/`) and is never overwritten by `/atlas-update` (Charter §2):

- **Custom CLI commands (`brain/howto/scripts/<cmd>.py`):** Drop any Python, shell, or PowerShell script into `brain/howto/scripts/` (or `brain/skills/<name>/scripts/`) and run it directly via `atlas.py <cmd> ...` or `atlas.py run <cmd> ...` (with `ATLAS_ROOT`, `ATLAS_BRAIN`, `ATLAS_SECRETS`, and `ATLAS_CORE_TOOLS` injected automatically). Inspect all extensions with `atlas.py ext`.
- **Custom skills (`brain/skills/<name>/SKILL.md`):** Add optional `triggers:` in YAML frontmatter for zero-token deterministic hook routing and include `scripts/` or `references/` subdirectories; `atlas.py wire` bundles them into both Claude Code and Antigravity.
- **Core skill overlays (`brain/skills/atlas-<core>/SKILL.md`):** Extend built-in skills (`atlas-calendar`, `atlas-close`, `atlas-coach`, `atlas-mail`, …) with your personal accounts, layer topology, and rules without touching `brain/_atlas/`.
- **Opt-in Stdlib MCP Server & Mobile Capture Bridge:** Expose 5 scoped Atlas tools (`atlas_find`, `atlas_context`, `atlas_where`, `atlas_calendar`, `atlas_todo`) to clients without a hook system via `atlas.py mcp-serve` (pure-stdlib stdio JSON-RPC 2.0); pull mobile voice memos, photos, and PDFs from WebDAV or a stateless HTTP relay into `brain/inbox/` via `atlas.py inbox pull`.
- **Proactive safety, background jobs & diagnostics:** `PreToolUse` (`< 20 ms`) enforces Charter §2 (`_atlas/`), Charter §4 (credential stores), and pre-write calendar bulk-delete protection before tool calls; run `atlas.py pulse --job warmup|coach-sync|cal-sync|mail-ingest|health-check --execute` from OS Cron / Task Scheduler; debug routing with `atlas.py trace "<prompt>"` and check all 4 hooks + latencies with `atlas.py probe --diagnose`.

## Updates and development

`/atlas-update` brings a new version into your Atlas without breaking what has grown there: a three-way comparison
keeps your local changes, merges where both sides changed, updates the router's core block but never your personal
part, adds new settings with defaults, re-wires and tests, and rolls back by itself on failure.

Maintainers (push rights to this repository) get **Atlas Dev**: the repository as a project inside their own Atlas, a
test suite (`python -I tests/run.py`) and a separate test Atlas (`python -I dev/sandbox.py`). See
[`CONTRIBUTING.md`](CONTRIBUTING.md).

## Repository layout

| Path | |
|---|---|
| `INSTALL.md` | the installation runbook for the agent (new install, second device, repair) |
| `core/` | becomes `brain/_atlas/`: charter, adapters, hooks, tool, procedures, templates, skills, subagents, upgrades |
| `skeleton/` | becomes the grown part of `brain/` (index, settings, tags, glossary, folder guides) |
| `modules/` | optional `developer` module + documentation for built-in dormant capabilities (`coach`) |
| `tests/`, `dev/` | test suite and test Atlas for developing Atlas |
| `CHANGELOG.md`, `CONTRIBUTING.md` | what changed per version; how to develop and release |

## Status

Version 2.1.0. Built from a setup in daily professional use, generalised for every part of life. Pure Python stdlib,
Chat-first by design (modular `< 900`-line CLI router; 4-signal RRF + Temporal Decay search with compound decomposition; `< 20 ms` proactive
`PreToolUse` safety hook & `< 25 ms` prompt fast-path with `/swarm` & subagent hook isolation, pushback/correction
lesson verification, and locked Git sync;
Sleep-Time Consolidation & Bi-Temporal Fact Conflict Scanner; opt-in stdio MCP Server & WebDAV/HTTP Relay Mobile Capture
Bridge; native Markdown calendar & smart to-do hub with Google Calendar + Apple iCloud / CalDAV `VEVENT`/`VTODO` sync;
zero local HTML dashboards; Hybrid Multi-Horizon Coach Capability Engine). The Antigravity and Claude Code wiring follows
the official docs as of 2026-12-03; verified checks are listed in [`core/adapters.md`](core/adapters.md).
