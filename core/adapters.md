# Adapters: how Atlas plugs into each agent

Verified: **2026-12-03** against the official docs listed below. `/atlas-update` compares this page with the current
official documentation and proposes changes (charter §7). Anything marked *unconfirmed* must be tested on the real
machine (`atlas.py probe`, a fresh chat) and fixed here when it turns out differently.

## Official sources (the only basis for changes)

| Agent | Sources |
|---|---|
| Claude Code (Anthropic) | `code.claude.com/docs` (memory, skills, hooks, settings, permissions; index: `code.claude.com/docs/llms.txt`), `docs.claude.com`, `docs.anthropic.com` |
| Antigravity (Google) | `antigravity.google/docs` (rules, skills, hooks, mcp, settings, customization-discovery, migration), `ai.google.dev/gemini-api/docs/antigravity-agent` |
| Atlas itself | the `life-atlas` repository (`state.json` → `upstream`) |

Blogs, forums and videos are hints only. On 2026-11-07 third-party pages still showed outdated Antigravity paths
(`.agent/` instead of `.agents/`) and an unofficial removal date for workflows.

## How to tell which agent you are

- **Claude Code**: tools named like `Read`, `Edit`, `Bash`/`PowerShell`, `Skill`; config in `.claude/` and `~/.claude/`;
  project instructions from `CLAUDE.md`.
- **Antigravity**: the Antigravity app, IDE or CLI (Gemini models); config in `.agents/` and `~/.gemini/`; rules from
  `AGENTS.md`/`GEMINI.md`.

## Default: project scope (ROOT is the project / workspace)

`atlas.py wire --agent <claude|antigravity>` (scope `project`) writes into ROOT only:

| Atlas needs | Claude Code | Antigravity |
|---|---|---|
| Router in every chat | `ROOT/CLAUDE.md` with `@brain/ROUTER.md` (relative import; max import depth 4) | `ROOT/GEMINI.md` with `@[Atlas router](brain/ROUTER.md)` (include syntax documented for `AGENTS.md`, `GEMINI.md`, `.agents/rules/*.md`; relative to the rule file). Fallback `--router-mode copy`: router copied between `atlas:router` markers, kept in sync by the session hook. Limit 24,000 bytes per rule file after includes |
| Why these file names | Claude Code reads `CLAUDE.md`, and since v2.1.277 also `AGENTS.md`; using only `CLAUDE.md` keeps the router from loading twice | Antigravity reads `AGENTS.md` and `GEMINI.md`; using `GEMINI.md` keeps Claude Code from loading it |
| Skills | `ROOT/.claude/skills/<name>/SKILL.md` | `ROOT/.agents/skills/<name>/SKILL.md` (`description` required) |
| Hooks | `ROOT/.claude/settings.json` → `hooks.SessionStart`, `UserPromptSubmit`, `PreToolUse`, `Stop` | `ROOT/.agents/hooks.json` → hook `"atlas"`: `SessionStart`, `PreInvocation`, `PreToolUse`, `Stop` |
| Project rules, loaded only when the repo is touched | `ROOT/.claude/rules/atlas-<slug>.md` with `paths: - "code/<repo>/**"` (patterns relative to the working folder). Claude Code also loads the repo's own `CLAUDE.md` natively when it reads files in `code/<repo>/` | `ROOT/.agents/rules/atlas-<slug>.md` with `trigger: glob`, `globs: code/<repo>/**`. Nested `AGENTS.md` are **not** loaded natively (only workspace folder and parents): the router tells the agent to read them |
| Projects outside ROOT | no path rules (patterns are relative); routing by the hook; `wire --grant` adds the folder to `permissions.additionalDirectories` plus `Edit`/`Read` allow rules (`//abs` form, **unconfirmed** for Windows drive letters) | routing by the hook; Antigravity's default sandbox restricts file/shell actions outside the active workspace root (triggering review prompts or blocks depending on permission preset), so keep repositories inside `ROOT/code/` whenever possible |
| Memory | `autoMemoryDirectory` → `ROOT/brain/_atlas/memory` (absolute path; confirmed in project settings 2026-11-07); first 200 lines / 25 KB of `MEMORY.md` load at start | no documented memory redirect; the router names `brain/_atlas/memory/MEMORY.md`; Antigravity's `/learn` (manual, writes rules/skills, not facts) is steered into the brain by the router and adopted by `atlas.py adopt` |
| Subagents | `ROOT/.claude/agents/atlas-search.md`, `atlas-maintainer.md` (big searches and weekly maintenance outside the main chat) | `ROOT/.agents/plugins/atlas-subagents/` (`plugin.json` + `agents/{atlas-search,atlas-maintainer}.md` with `subagent: true`, `mainAgent: false`, and Antigravity tool names; user scope: `~/.gemini/config/plugins/atlas-subagents-<slug>-user/`) |
| On the phone | Claude app with Remote Control of the session on the computer: the session runs in ROOT, hooks and brain work as usual | Antigravity app connected to the instance on the computer: same |
| Workflows | – | deprecated in favour of skills |

Optional **user scope** (`--scope user`): the same router, hooks, skills and subagents in `~/.claude/` and `~/.gemini/`
(`~/.gemini/AGENTS.md`, `~/.gemini/config/hooks.json`, `~/.gemini/config/skills/`, `~/.gemini/config/plugins/`), so Atlas
is also present in chats opened elsewhere. No path rules (they are relative to each chat's folder). Not needed when every
chat starts in ROOT.

## Hook protocol

| | Claude Code | Antigravity |
|---|---|---|
| Session start | stdin `session_id`, `cwd`, `source`; output `hookSpecificOutput.additionalContext` | `SessionStart` fires when a chat tab or `/swarm` worker is initialized (before user input; Antigravity 2.0 drops `SessionStart.injectSteps` from the transcript): Atlas warms up Git pull and SQLite index under a non-blocking cross-platform `_git_sync_lock` + 30 s `warmup.stamp` fast-path cooldown (preventing concurrent `.git/FETCH_HEAD` races and `state.json` bloat when multiple Swarm workers spawn together) and emits `{}` without consuming `last_briefing` |
| Each user message | `UserPromptSubmit`: stdin `prompt`, `cwd`, `session_id`; output `hookSpecificOutput.additionalContext` | `PreInvocation` runs before **every** model call; Atlas exits immediately (`< 25 ms` fast-path) when `invocationNum != 0`, on `/swarm` workers & background subagents (empty `lastUserInput` with no `USER_INPUT` step, `[swarm]`/`[board]`/`[monitor]`/`[Message] timestamp=` wakeups, or native `isSubagent`/`parentConversationId` fields), and on stale coordinator board wakeups (unchanged `last_user_step`); stdin `lastUserInput`, `conversationId`; on the first turn of each conversation/day prepends `session_text` (`Atlas · ok` + daily briefing / task check-in); output always uses `injectSteps: [{systemMessage: {systemMessage: …}}]` (`ephemeralMessage` is deprecated in Antigravity 2.0 and no longer emitted since Atlas `v1.8.2`). Optional opt-in `briefing_user_markdown: true` in `brain/settings.md` (default `false` for zero risk) attaches `metadata.user_markdown` with the compact briefing on Turn 1 per official hook spec |
| Before tool call | `PreToolUse`: runs `< 20 ms` (before `atlas_lib` imports); emits pure-ASCII JSON (`encode_basestring_ascii`, safe on Windows `cp1252`); blocks direct writes to core `brain/_atlas/` (Charter §2 — allowing legitimate `atlas.py` CLI calls, Grown `_atlas/memory/`, and non-journal/non-backup `_atlas/migrations/` files such as `plan.json`/`progress.md`), direct access to credential stores (`~/.ssh/`, `~/.aws/`, browser password DBs, `brain/_secrets/` — Charter §4), and accidental bulk deletion of open tasks in `brain/calendar/*.md` *before* writes. Strictly **fail-open** live (`exit 0`), **fail-fast** under `ATLAS_PROBE=1` (`atlas.py probe` verifies both allow and pure-ASCII deny `pre_tool_use` samples) | `PreToolUse`: same `< 20 ms` pre-import safety guard wired in `.agents/hooks.json` (`"atlas"`), emitting pure-ASCII JSON (`encode_basestring_ascii`) and enforcing Charter §2 (core `_atlas/`, allowing `_atlas/memory/` and non-journal/non-backup `_atlas/migrations/` files), Charter §4 (credential stores / `_secrets/`), and pre-write calendar task bulk-delete protection — intentionally kept active for autonomous `/swarm` workers & subagents. Strictly **fail-open** live (`exit 0`), **fail-fast** under `ATLAS_PROBE=1` |
| End of turn | `Stop`: stdin `stop_hook_active`, `last_assistant_message`, `transcript_path`, `session_id`; continue with `{"decision": "block", "reason": …}`; built-in loop guard, cap 8 | `Stop`: stdin `terminationReason` (`"NO_TOOL_CALL"` on normal completion), `continuationActive`, `fullyIdle`, `lastUserInput`, `transcriptPath`; continue with `{"decision": "continue", "reason": …}`; checks `continuationActive` plus a fallback guard in `state.json`. Swarm workers & subagents never receive `Atlas reminder` nudges; pure coding workers that did not touch `brain/` or emit `Atlas:` exit without touching `brain/.git`, while brain-touching subagents (`atlas-maintainer`) keep `daily_log`, auto-heal, locked auto-commit, and Calendar Safety Guard |
| Command shell | Git Bash on Windows by default (PowerShell without Git Bash) | Windows `cmd`/PowerShell and POSIX `sh`: `wire` writes OS- and agent-specific quoting (Windows backslashes + 8.3 short paths / double quotes for `cmd /c`, `shlex.quote` on POSIX) so every shell executes hooks cleanly |

What the session hook always does, in both agents: print `Atlas · ok` (the heartbeat the router checks for), pull the
brain from its remote (≤ 8 s, aborts cleanly on conflict), then add the daily briefing or only what is due today.
If a future agent version drops or renames these events, the heartbeat goes missing and the router starts heal mode
(`procedures/update.md` §2).

## What `wire` writes, and how it is undone

Every changed file is backed up to `brain/_atlas/migrations/<run>/wiring-backup/` first. Blocks are marked
`<!-- atlas:start -->` … `<!-- atlas:end -->`; hook entries are identified by `atlas_hook.py` (Claude) or the key
`atlas` (Antigravity); skills, rules and subagent plugins by their folder or `atlas-` prefix. `atlas.py unwire --agent …`
removes exactly these parts. Content outside them is never touched; an unreadable JSON file stops the wiring.

## Verified checks

- [x] Antigravity: `@[Atlas router](brain/ROUTER.md)` in `ROOT/GEMINI.md` loads the router (`wire --router-mode copy` remains as fallback).
- [x] Antigravity: `trigger: glob` rules fire for `code/<repo>/**` when the agent edits files there.
- [x] Antigravity: workspace sandbox restricts operations outside `ROOT` by default (review prompt / block depending on permission preset) → keep repos inside `ROOT/code/` whenever possible.
- [x] Antigravity: Windows hook quoting hardened for `cmd /c` & POSIX (`wire`); `PreInvocation` emits `systemMessage` on all turns (`ephemeralMessage` retired as deprecated).
- [x] Antigravity: transcript format for the stop hook's work detection (`transcript.jsonl` / `transcriptPath`).
- [x] Claude Code & Antigravity: `PreToolUse` safety hook (`< 20 ms`, fail-open live / fail-fast `ATLAS_PROBE=1`) and opt-in Antigravity Turn-1 `metadata.user_markdown` (`briefing_user_markdown: true`).
- [x] Claude Code: `paths:` rules and nested `CLAUDE.md` load when files in `code/<repo>/` are read (`/context`).
