"""Atlas command-line tool (thin lazy CLI router). Python 3 standard library only.

Layout: ROOT (the folder you open in Claude Code or Antigravity, e.g. C:/Atlas)
          brain/   the knowledge base, a Git repository (this tool lives in brain/_atlas/tools/)
          code/    code repositories Atlas manages (each its own Git repository; optional)
          CLAUDE.md, GEMINI.md, .claude/, .agents/   wiring written by `wire`

Run with:  python -I <ROOT>/brain/_atlas/tools/atlas.py [--root ROOT] <command> [options]
Every command that changes something is a dry run unless `--execute` is given.

Subcommand implementations live in `atlas_lib/cli_{core,cal,coach,update}.py` (lazy-loaded on dispatch)
and shared frontmatter parsing lives in `atlas_lib/frontmatter.py`.
"""
import argparse
import importlib
import os
import sys

sys.dont_write_bytecode = True

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

BUILTIN_COMMANDS = {
    "init", "wire", "unwire", "routes", "projects", "index", "find", "where", "graph", "context",
    "link", "conflicts", "consolidate", "mcp-serve", "inbox", "mark", "adopt", "code-sync", "probe",
    "trace", "pulse", "check", "deadlines", "calendar", "cal", "todo", "coach", "inventory", "move",
    "verify", "undo", "core-diff", "core-apply", "core-accept", "dev-check", "dev-setup", "state",
    "mail", "ext", "run",
}

_COMPAT_MODS = ("cli_core", "cli_cal", "cli_coach", "cli_update", "frontmatter", "graph_engine")


def _load(mod_name):
    return importlib.import_module(f"atlas_lib.{mod_name}")


def __getattr__(name):
    """Preserve 100% module-level backwards compatibility for tests, hooks, and user scripts."""
    for mod_name in _COMPAT_MODS:
        mod = _load(mod_name)
        if hasattr(mod, name):
            return getattr(mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _extract_root_and_cmd(argv):
    root_arg = None
    cmd_idx = None
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--root" and i + 1 < len(argv):
            root_arg = argv[i + 1]
            i += 2
            continue
        if tok.startswith("--root="):
            root_arg = tok.split("=", 1)[1]
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        cmd_idx = i
        break
    return root_arg, cmd_idx


def _build_parser():
    ap = argparse.ArgumentParser(prog="atlas.py", description="Atlas knowledge-system tool (stdlib only).")
    ap.add_argument("--root", help="Atlas folder (default: inferred from this script's location)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init")
    p.add_argument("--source", required=True)
    p.add_argument("--name")
    p.add_argument("--language")
    p.add_argument("--modules", default="")
    p.add_argument("--execute", action="store_true")

    for name in ("wire", "unwire"):
        p = sub.add_parser(name)
        p.add_argument("--agent", choices=("claude", "antigravity"), required=True)
        p.add_argument("--scope", choices=("project", "user"), default="project")
        p.add_argument("--python", help="interpreter for the hooks (default: the one running this tool)")
        p.add_argument("--user-home", help="for tests: use this folder instead of ~")
        p.add_argument("--router-mode", choices=("include", "copy"), default="include")
        p.add_argument("--grant", action="store_true",
                       help="claude: let Atlas work in project folders outside ROOT without permission prompts")
        p.add_argument("--execute", action="store_true")

    p = sub.add_parser("routes")
    p.add_argument("--execute", action="store_true")
    sub.add_parser("projects")
    sub.add_parser("index")

    p = sub.add_parser("find")
    p.add_argument("terms", nargs="+")
    p.add_argument("--limit", type=int, default=12)
    p.add_argument("--no-text", action="store_true", help="frontmatter only, skip the full-text pass")

    p = sub.add_parser("where", help="canonical placement & grouping guide before filing knowledge")
    p.add_argument("terms", nargs="*", help="topic words to check for existing pages & matching folder")

    p = sub.add_parser("graph", help="inspect a page's outlinks, backlinks, and unlinked mentions")
    p.add_argument("page", help="page path, stem, title, or alias")
    p.add_argument("--json", action="store_true", help="output JSON")

    p = sub.add_parser("context", help="assemble a token-budgeted Markdown context dossier")
    p.add_argument("target", help="page path, Target#Section, or search query")
    p.add_argument("--hops", type=int, default=1, help="neighbor hops to expand (default: 1)")
    p.add_argument("--budget", type=int, default=24000, help="character budget for dossier (default: 24000)")

    p = sub.add_parser("link", help="retroactive wiki-linking for existing brains")
    p.add_argument("--scan", action="store_true", help="scan unlinked entity mentions and journal paths (default)")
    p.add_argument("--journals", action="store_true", help="link valid literal brain/ file paths in journal/**/*.md")
    p.add_argument("--related", action="store_true", help="add unambiguous entity mentions to YAML frontmatter related:")
    p.add_argument("--inline", action="store_true", help="link first unambiguous mention per target in body prose")
    p.add_argument("--json", action="store_true", help="output JSON")
    p.add_argument("--execute", action="store_true")

    p = sub.add_parser("conflicts", help="manage & scan fact contradictions in _atlas/conflicts.json")
    p.add_argument("action", nargs="?", default="list", choices=("list", "add", "resolve", "scan"))
    p.add_argument("target_id", nargs="?", help="conflict ID for `resolve`")
    p.add_argument("--id", help="conflict ID for `resolve`")
    p.add_argument("--pages", nargs="+", help="affected brain page paths for `add`")
    p.add_argument("--summary", help="contradiction summary for `add`")
    p.add_argument("--resolution", help="resolution note for `resolve`")
    p.add_argument("--scan", action="store_true", help="run read-only bi-temporal fact conflict scanner")
    p.add_argument("--record", action="store_true", help="record scanned conflict candidates into conflicts.json")
    p.add_argument("--limit", type=int, default=50, help="max scanned candidates (default: 50)")
    p.add_argument("--all", action="store_true", help="include resolved conflicts in `list`")
    p.add_argument("--json", action="store_true", help="output JSON")

    p = sub.add_parser("consolidate", help="0-token sleep-time episodic->semantic journal consolidation dossier")
    p.add_argument("--days", type=int, default=30, help="journal lookback window in days (default: 30)")
    p.add_argument("--json", action="store_true", help="output JSON")

    sub.add_parser("mcp-serve", help="opt-in pure-stdlib JSON-RPC 2.0 MCP server over stdio")

    p = sub.add_parser("inbox", help="mobile capture bridge (`pull` from WebDAV or HTTP relay into brain/inbox/)")
    p.add_argument("action", nargs="?", default="pull", choices=("pull",))
    p.add_argument("--source", choices=("auto", "webdav", "relay"), default="auto")
    p.add_argument("--url", default="", help="WebDAV folder URL or HTTP relay base URL")
    p.add_argument("--token", default="", help="Bearer token for HTTP relay")
    p.add_argument("--user", default="", help="WebDAV username")
    p.add_argument("--password", default="", help="WebDAV password")
    p.add_argument("--limit", type=int, default=25, help="max files per pull (default: 25)")
    p.add_argument("--ack", action="store_true", help="acknowledge pulled items on relay (only with --execute)")
    p.add_argument("--execute", action="store_true")
    p.add_argument("--json", action="store_true", help="output JSON")

    p = sub.add_parser("mark")
    p.add_argument("kind", choices=("maintenance", "update-check"))

    p = sub.add_parser("adopt")
    p.add_argument("--execute", action="store_true")
    p.add_argument("--global", dest="include_global", action="store_true", help="also ~/.gemini (affects all workspaces)")
    p.add_argument("--keep", help="leave this item where it is and stop reporting it")

    p = sub.add_parser("code-sync")
    p.add_argument("--execute", action="store_true")

    p = sub.add_parser("probe")
    p.add_argument("--agent", choices=("claude", "antigravity"), help="default: all wired agents")
    p.add_argument("--scope", choices=("project", "user"), default="project")
    p.add_argument("--user-home")
    p.add_argument("--diagnose", action="store_true",
                   help="measure hook fast-path & pre_tool_use latency, git sync status, .base/ integrity, and hook_errors.log")

    p = sub.add_parser("trace", help="0-token read-only hook debugger (routing, domain routers, signals, entity leads, FTS5 bm25)")
    p.add_argument("prompt", nargs="+", help="prompt text to trace")
    p.add_argument("--cwd", help="simulated working directory (default: ROOT)")
    p.add_argument("--json", action="store_true", help="output JSON")

    p = sub.add_parser("pulse", help="idempotent, fail-open 0-token background/cron entry point")
    p.add_argument("--job", choices=("warmup", "coach-sync", "cal-sync", "mail-ingest", "health-check"),
                   help="single pulse job to run (default: warmup)")
    p.add_argument("--all", action="store_true", help="run all pulse jobs in sequence")
    p.add_argument("--execute", action="store_true", help="apply mutating sync/ingest steps")
    p.add_argument("--quiet", action="store_true", help="suppress status output")

    p = sub.add_parser("check")
    p.add_argument("--fix", action="store_true",
                   help="mechanical repairs: [[wikilinks]], moved-page links, tag synonyms, SQLite cache, routes")
    p.add_argument("--tokens", action="store_true",
                   help="print token/byte budget breakdown (ROUTER.md, skill descriptions, MEMORY.md, INDEX.md, Turn-1 hook)")

    p = sub.add_parser("deadlines")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--all", action="store_true")
    p.add_argument("--ics")

    p = sub.add_parser("calendar")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--all", action="store_true")
    p.add_argument("--include-done", action="store_true")
    p.add_argument("--for", dest="for_role", choices=("coach",), help="filtered view for a specific role (e.g. coach)")
    p.add_argument("--init", action="store_true", help="harvest existing dates, birthdays and open to-dos into calendar/README.md")
    p.add_argument("--ics", help="export calendar timeline to an .ics file")
    p.add_argument("--sync", action="store_true", help="run bidirectional external calendar sync (Google/CalDAV) before listing")
    p.add_argument("--sync-ics", action="store_true", help="merge upcoming events from settings.md calendar_ics or --ics-source")
    p.add_argument("--ics-source", help="URL or file path of an .ics feed")
    p.add_argument("--execute", action="store_true")

    p = sub.add_parser("cal", help="multi-provider (Google Calendar + Apple iCloud / CalDAV) sync, FreeBusy, invites & RSVP")
    p.add_argument(
        "action", nargs="?", default="status",
        choices=("auth", "discover", "sync", "status", "list", "show", "freebusy", "create", "rsvp", "conflicts"),
        help="calendar sync action (default: status)",
    )
    p.add_argument("target", nargs="*", help="query, event uid, or title text")
    p.add_argument("--account", "-a", help="account id (e.g. personal, work, icloud, nextcloud)")
    p.add_argument(
        "--provider",
        choices=("gcal", "google", "icloud", "apple", "caldav", "nextcloud", "owncloud", "fastmail", "mailbox", "posteo", "gmx", "webde"),
        help="calendar provider/preset for `auth`",
    )
    p.add_argument("--url", help="CalDAV server URL")
    p.add_argument("--username", "-u", help="Apple ID or CalDAV username for `auth`")
    p.add_argument("--password", help="App-Specific Password or CalDAV password")
    p.add_argument("--password-stdin", action="store_true", help="read CalDAV password securely from stdin")
    p.add_argument("--verify", action="store_true", help="verify stored CalDAV credentials in `brain/_secrets/caldav.env`")
    p.add_argument("--skip-verify", action="store_true", help="save CalDAV credentials without immediate network probe")
    p.add_argument("--init-env", action="store_true", help="create commented `brain/_secrets/caldav.env` template (chmod 600)")
    p.add_argument("--client-json", help="path to Google Cloud OAuth Desktop-App client_secret_*.json")
    p.add_argument("--client-id", help="Google OAuth client ID")
    p.add_argument("--client-secret", help="Google OAuth client secret")
    p.add_argument("--broker-url", help="optional OAuth token broker URL")
    p.add_argument("--login-hint", help="optional Google account email hint for OAuth consent")
    p.add_argument("--code", help="OAuth authorization code (internal loopback callback)")
    p.add_argument("--redirect-uri", help="OAuth redirect URI (internal loopback callback)")
    p.add_argument("--verifier", help="PKCE code_verifier (internal loopback callback)")
    p.add_argument("--no-browser", action="store_true", help="print auth URL without launching browser")
    p.add_argument("--dry-run", action="store_true", help="preview sync actions without writing")
    p.add_argument("--execute", action="store_true", help="apply changes")
    p.add_argument("--yes", action="store_true", help="explicitly confirm safety-gated invite/Meet/RSVP actions")
    p.add_argument("--pull-only", action="store_true", help="only pull remote deltas into Atlas")
    p.add_argument("--push-only", action="store_true", help="only push local Atlas changes to remote calendar")
    p.add_argument("--allow-bulk-delete", action="store_true", help="override bulk-delete circuit breaker (>3 deletes)")
    p.add_argument("--reformat", action="store_true", help="re-push updated Atlas summary/color formatting for existing synced events")
    p.add_argument("--quiet", action="store_true", help="suppress output on sync")
    p.add_argument("--layer", help="filter or target calendar layer id/file")
    p.add_argument("--calendar-id", help="explicit remote calendarId override for `create`")
    p.add_argument("--query", "-q", help="search filter for `list`/`show`/`rsvp`")
    p.add_argument("--days", type=int, default=30, help="horizon in days (default: 30; 7 for freebusy)")
    p.add_argument("--past", type=int, default=0, help="include past N days in `list`")
    p.add_argument("--include-done", action="store_true", help="include `[x]`/`[-]` items in `list`")
    p.add_argument("--date", help="date (`YYYY-MM-DD`, `tomorrow`, `+Nd`) for `create` or `freebusy` start")
    p.add_argument("--end-date", help="optional inclusive end date (`YYYY-MM-DD`, `+Nd`) for multi-day events in `create`")
    p.add_argument("--time", help="time (`HH:MM` or `HH:MM-HH:MM`) for `create`")
    p.add_argument("--title", help="event title for `create`")
    p.add_argument("--location", help="event location for `create`")
    p.add_argument("--description", help="event description for `create`")
    p.add_argument("--attendees", help="comma-separated attendee emails for `create` (triggers Safety-Gate)")
    p.add_argument("--meet", action="store_true", help="generate Google Meet link for `create` (triggers Safety-Gate)")
    p.add_argument("--rrule", help="optional RFC 5545 RRULE for `create`")
    p.add_argument("--kind", default="event", help="Atlas kind for `create` (default: event)")
    p.add_argument("--status", choices=("accepted", "declined", "tentative"), help="RSVP response status")
    p.add_argument("--start-hour", type=int, default=8, help="freebusy day window start hour (default: 8)")
    p.add_argument("--end-hour", type=int, default=20, help="freebusy day window end hour (default: 20)")
    p.add_argument("--min-min", type=int, default=30, help="minimum free slot duration in minutes (default: 30)")
    p.add_argument("--local-only", action="store_true", help="compute freebusy strictly from local Brain layers")
    p.add_argument("--resolve", help="conflict ID to resolve")
    p.add_argument("--action", dest="resolve_action", choices=("link", "keep-both", "use-atlas", "use-remote", "use-google", "dismiss"))
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")

    p = sub.add_parser("todo", help="quick task triage: list, done, skip, reopen, move, unschedule, add, review")
    p.add_argument("action", nargs="?", default="list",
                   choices=("list", "done", "skip", "reopen", "move", "unschedule", "add", "review"),
                   help="task action (default: list)")
    p.add_argument("target", nargs="*", help="task `#number`, task substring, or text for `add`")
    p.add_argument("--to", "--date", dest="to", help="target date (`YYYY-MM-DD`, `+3d`, `+1w`, `today`, `tomorrow`, `auto`)")
    p.add_argument("--time", help="optional time (`HH:MM` or `HH:MM-HH:MM`) for dated `add`")
    p.add_argument("--kind", default="todo", help="timeline kind (`todo`, `event`, `deadline`, `blocked`, `goal`)")
    p.add_argument("--cal", "--layer", dest="cal_layer", help="optional target calendar layer file under `brain/calendar/`")
    p.add_argument("--prio", choices=("high", "med", "low"), default="med", help="priority for `add`/`unschedule`")
    p.add_argument("--file", help="brain-relative `.md` path")
    p.add_argument("--line", type=int, help="1-based line number (`0` for frontmatter `due:`)")
    p.add_argument("--text", help="optional task text alias for `add`")
    p.add_argument("--days", type=int, default=None, help="horizon in days (`--all` default 365; `review` default 7)")
    p.add_argument("--all", action="store_true", help="include upcoming scheduled tasks in `list`")
    p.add_argument("--json", action="store_true", help="output JSON (for `review`)")
    p.add_argument("--execute", action="store_true", help="accepted for CLI consistency")

    p = sub.add_parser("coach")
    p.add_argument(
        "action", nargs="?", default="context",
        choices=(
            "context", "status", "auth-strava", "auth-google-health", "auth-hammerhead", "auth-garmin", "auth-intervals",
            "sync", "note", "zwo", "fit", "push", "history", "inspect", "compare", "simulate", "field-test",
            "set-profile", "add-rule",
        ),
        help="coach action (default: context)",
    )
    p.add_argument("--dsl", help="cycling workout DSL string for `simulate`")
    p.add_argument("--solve", nargs="?", const="all", default=None, help="run 1-Hz inverse bisection solver in `simulate`")
    p.add_argument("--prior-kj", "--preload-kj", dest="prior_kj", type=float, default=0.0)
    p.add_argument("--preload-sup-kj", "--prior-sup-kj", dest="preload_sup_kj", type=float, default=0.0)
    p.add_argument("--cho-g-h", default="60.0")
    p.add_argument("--form-pct", default="0.0")
    p.add_argument("--alt-m", type=float, default=0.0)
    p.add_argument("--temp-c", type=float, default=None)
    p.add_argument("--heat-accl-days", type=int, default=0)
    p.add_argument("--indoor", action="store_true")
    p.add_argument("--drivetrain-loss", nargs="?", const=2.4, default=0.0, type=float)
    p.add_argument("--cp", type=float, default=None)
    p.add_argument("--w-prime", type=float, default=None)
    p.add_argument("--mass-kg", type=float, default=None)
    p.add_argument("--tau-w-mult", type=float, default=None)
    p.add_argument("--working-cp", type=float, default=None)
    p.add_argument("--working-w-prime", type=float, default=None)
    p.add_argument("--working-cp-source")
    p.add_argument("--working-cp-ttl", type=int, default=None)
    p.add_argument("--working-cp-note")
    p.add_argument("--indoor-cp-offset", type=int, default=None)
    p.add_argument("--cda-drops", type=float, default=None)
    p.add_argument("--bike-weight", type=float, default=None)
    p.add_argument("--auto-accept-field-tests", nargs="?", const="true", default=None)
    p.add_argument("--backfill-peaks", action="store_true")
    p.add_argument("--sick", action="store_true")
    p.add_argument("--fit-tau")
    p.add_argument("--run-splits")
    p.add_argument("--grade", default=None)
    p.add_argument("--morin")
    p.add_argument("--re")
    p.add_argument("--hr-max", type=int)
    p.add_argument("--kfa", type=float)
    p.add_argument("--creatine")
    p.add_argument("--age", type=int)
    p.add_argument("--sex", choices=("male", "female", "M", "F", "m", "f"))
    p.add_argument("--title")
    p.add_argument("--init", action="store_true")
    p.add_argument("--mode", choices=("auto", "daily", "checkin", "plan-14d", "macro", "dna"), default="auto")
    p.add_argument("--depth", choices=("auto", "simple", "standard", "pro"), default="auto")
    p.add_argument("--query")
    p.add_argument("--deep-dive")
    p.add_argument("--date")
    p.add_argument("--text")
    p.add_argument("--rpe", type=int)
    p.add_argument("--rhr", type=int)
    p.add_argument("--hrv", type=float)
    p.add_argument("--weight", type=float)
    p.add_argument("--sleep", type=float)
    p.add_argument("--sleep-quality")
    p.add_argument("--soreness", type=int)
    p.add_argument("--leg-pain", type=int)
    p.add_argument("--fatigue-7d", type=int)
    p.add_argument("--activity-id")
    p.add_argument("--log-workout", action="store_true")
    p.add_argument("--duration", type=int)
    p.add_argument("--days", type=int, default=None)
    p.add_argument("--health-days", type=int, default=None)
    p.add_argument("--months", type=int, default=6)
    p.add_argument("--year", type=int, default=None)
    p.add_argument("--search")
    p.add_argument("--limit", type=int, default=80)
    p.add_argument("--no-stream-fetch", action="store_true")
    p.add_argument("--from-date")
    p.add_argument("--to-date")
    p.add_argument("--sport")
    p.add_argument("--epoch-a")
    p.add_argument("--epoch-b")
    p.add_argument("--unit", default="1")
    p.add_argument("--all-14d", action="store_true")
    p.add_argument("--mock-file")
    p.add_argument("--wellness-mock")
    p.add_argument("--google-health-mock")
    p.add_argument("--mock-dir")
    p.add_argument("--client-json")
    p.add_argument("--login-hint")
    p.add_argument("--verifier")
    p.add_argument("--redirect-uri")
    p.add_argument("--renew", action="store_true")
    p.add_argument("--client-id")
    p.add_argument("--client-secret")
    p.add_argument("--broker-url")
    p.add_argument("--access-token")
    p.add_argument("--refresh-token")
    p.add_argument("--code")
    p.add_argument("--email")
    p.add_argument("--password")
    p.add_argument("--mfa-code")
    p.add_argument("--tokens-json")
    p.add_argument("--athlete-id")
    p.add_argument("--api-key")
    p.add_argument("--sync", action="store_true")
    p.add_argument("--no-sync", action="store_true")
    p.add_argument("--recreate", action="store_true")
    p.add_argument("--execute", action="store_true")

    p = sub.add_parser("inventory")
    p.add_argument("--out", required=True)
    p.add_argument("--scan", help="folder to map (default: the home directory)")
    p.add_argument("--budget", type=int, default=600, help="seconds for the file walk")

    p = sub.add_parser("move")
    p.add_argument("--plan", required=True)
    p.add_argument("--section")
    p.add_argument("--execute", action="store_true")
    p = sub.add_parser("verify")
    p.add_argument("--journal", required=True)
    p = sub.add_parser("undo")
    p.add_argument("--journal", required=True)
    p.add_argument("--execute", action="store_true")

    for name in ("core-diff", "core-apply"):
        p = sub.add_parser(name)
        p.add_argument("--source", help="life-atlas folder or URL (default: state upstream)")
        p.add_argument("--hard", action="store_true", help="hard-overwrite all _atlas/ core files")
        p.add_argument("--execute", action="store_true")
        if name == "core-apply":
            p.add_argument("--rollback", help="restore the core backed up by this run id")
            p.add_argument("--user-home", help="for tests: use this folder instead of ~ when re-wiring")
            p.add_argument("--bootstrapped", action="store_true", help=argparse.SUPPRESS)

    p = sub.add_parser("core-accept")
    p.add_argument("--source", help="life-atlas folder or URL (default: state upstream)")
    p.add_argument("files", nargs="+", help="core files (or ROUTER.md) whose conflict you merged by hand")
    p = sub.add_parser("dev-check")
    p.add_argument("--repo", help="life-atlas repository URL (default: state upstream)")
    p = sub.add_parser("dev-setup")
    p.add_argument("--repo")
    p.add_argument("--execute", action="store_true")

    p = sub.add_parser("state")
    p.add_argument("--set", nargs="*", help="key=value (value 'now' = current time)")

    p = sub.add_parser("ext", help="list update-safe user extensions (`skills/`, `howto/scripts/`, `_secrets/`)")
    p.add_argument("--json", action="store_true", help="output JSON")

    p = sub.add_parser("run", help="run a custom user command from `brain/howto/scripts/` or `brain/skills/*/scripts/`")
    p.add_argument("target_cmd", help="custom command name (see `atlas.py ext`)")
    p.add_argument("cmd_args", nargs=argparse.REMAINDER, help="arguments passed to the user script")

    sub.add_parser("mail", help="multi-account IMAP client & safety-gated organizer (delegates to atlas_mail.py)")
    return ap


_DISPATCH = {
    "init": ("cli_core", "cmd_init"),
    "routes": ("cli_core", "cmd_routes"),
    "projects": ("cli_core", "cmd_projects"),
    "index": ("cli_core", "cmd_index"),
    "probe": ("cli_core", "cmd_probe"),
    "trace": ("cli_core", "cmd_trace"),
    "pulse": ("cli_core", "cmd_pulse"),
    "find": ("cli_core", "cmd_find"),
    "where": ("cli_core", "cmd_where"),
    "graph": ("cli_core", "cmd_graph"),
    "context": ("cli_core", "cmd_context"),
    "link": ("cli_core", "cmd_link"),
    "conflicts": ("cli_core", "cmd_conflicts"),
    "consolidate": ("cli_core", "cmd_consolidate"),
    "mcp-serve": ("cli_core", "cmd_mcp_serve"),
    "inbox": ("cli_core", "cmd_inbox"),
    "mark": ("cli_core", "cmd_mark"),
    "adopt": ("cli_core", "cmd_adopt"),
    "code-sync": ("cli_core", "cmd_code_sync"),
    "check": ("cli_core", "cmd_check"),
    "ext": ("cli_core", "cmd_ext"),
    "run": ("cli_core", "cmd_run"),
    "inventory": ("cli_core", "cmd_inventory"),
    "move": ("cli_core", "cmd_move"),
    "verify": ("cli_core", "cmd_verify"),
    "undo": ("cli_core", "cmd_undo"),
    "state": ("cli_core", "cmd_state"),
    "deadlines": ("cli_cal", "cmd_deadlines"),
    "calendar": ("cli_cal", "cmd_calendar"),
    "cal": ("cli_cal", "cmd_cal"),
    "todo": ("cli_cal", "cmd_todo"),
    "coach": ("cli_coach", "cmd_coach"),
    "core-diff": ("cli_update", "cmd_core_diff"),
    "core-accept": ("cli_update", "cmd_core_accept"),
    "dev-check": ("cli_update", "cmd_dev_check"),
    "dev-setup": ("cli_update", "cmd_dev_setup"),
}


def main():
    raw_argv = sys.argv[1:]
    root_arg, cmd_idx = _extract_root_and_cmd(raw_argv)
    if cmd_idx is not None:
        raw_cmd = raw_argv[cmd_idx]
        if raw_cmd == "mail":
            _load("cli_core").cmd_mail(root_arg, raw_argv[cmd_idx + 1:])
            return
        if raw_cmd == "run" and cmd_idx + 1 < len(raw_argv):
            cc = _load("cli_core")
            ns = argparse.Namespace(root=root_arg, target_cmd=raw_argv[cmd_idx + 1], cmd_args=raw_argv[cmd_idx + 2:])
            cc.cmd_run(ns)
            return
        if raw_cmd not in BUILTIN_COMMANDS:
            cc = _load("cli_core")
            _root, brain = cc.paths(argparse.Namespace(root=root_arg))
            user_cmds = cc._discover_user_commands(brain)
            norm = raw_cmd.lower().replace("_", "-")
            if norm in user_cmds:
                cc._exec_user_command(_root, brain, user_cmds[norm], raw_argv[cmd_idx + 1:])
                return

    args = _build_parser().parse_args()
    if args.cmd == "init" and not args.root:
        args.root = r"C:\Atlas" if os.name == "nt" else os.path.join("~", "Atlas")
    if args.cmd in ("wire", "unwire"):
        _load("cli_core").cmd_wire(args, remove=args.cmd == "unwire")
    elif args.cmd == "core-apply":
        cu = _load("cli_update")
        if args.rollback:
            cu.cmd_core_rollback(args)
        else:
            cu.cmd_core_diff(args, apply=True)
    else:
        mod_name, fn_name = _DISPATCH[args.cmd]
        getattr(_load(mod_name), fn_name)(args)


if __name__ == "__main__":
    main()
