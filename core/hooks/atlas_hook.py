"""Atlas hook for Claude Code and Google Antigravity. Python 3 standard library only. Fail-open.

Registered by `atlas.py wire` (project scope: <ROOT>/.claude/settings.json, <ROOT>/.agents/hooks.json):
  python -I <ROOT>/brain/_atlas/hooks/atlas_hook.py <agent> <event>
    agent: claude | antigravity
    event: session  (Claude SessionStart,      Antigravity SessionStart warm-up)
           prompt   (Claude UserPromptSubmit,  Antigravity PreInvocation, first invocation of a turn only)
           stop     (Claude Stop,              Antigravity Stop)

session: heartbeat `Atlas · ok`; pull the brain from its remote; once a day (settings) a briefing with actionable task
         check-in (done / reschedule / tackle now), upcoming calendar items, inbox, due maintenance/update checks,
         things Antigravity's /learn wrote outside Atlas, one question; in other chats only what is overdue or due today.
         In Antigravity, `SessionStart` warms up git/index/calendar server and `PreInvocation` (`invocationNum == 0`,
         first turn of each conversation/day) injects `session_text` via `systemMessage` so briefings are never lost.
prompt:  ROUTING first (project named by name, alias, folder, path, or the chat's folder; once per chat), learning
         signals ("remember", "from now on", corrections), then knowledge hints with their one-line summary.
         Prints nothing when nothing matches.
stop:    daily log line from the `Atlas:` line; auto-commit and push the brain; remind the agent to file what it
         learned (always after a learning signal, otherwise throttled; settings `reminder`).

Behaviour switches live in brain/settings.md (frontmatter). Any error ends with exit code 0 and no output.
"""
import os
import sys

sys.dont_write_bytecode = True

_PRE_PARSED_DATA = None
_PRE_RAW_STDIN = None
_AUTOMATED_BYTES = (b"<task-notification>", b"[SYSTEM NOTIFICATION", b"Subagent hand-back", b"<side-sessions-event>")

# Ultra-fast early exit (< 25 ms) BEFORE json/re/stdlib & `atlas_lib` imports on non-first Antigravity
# invocations (`invocationNum != 0`) and automated notifications (never skips under `ATLAS_PROBE=1`).
if __name__ == "__main__" and not os.environ.get("ATLAS_PROBE") and len(sys.argv) >= 3 and sys.argv[2] == "prompt":
    _ag_fast = sys.argv[1]
    if _ag_fast in ("claude", "antigravity"):
        try:
            _buf_fast = None if sys.stdin.isatty() else getattr(sys.stdin, "buffer", None)
            _raw_b = b"" if sys.stdin.isatty() else (_buf_fast.read() if _buf_fast is not None else sys.stdin.read().encode("utf-8", errors="replace"))
            if _ag_fast == "antigravity" and _raw_b:
                _kpos = _raw_b.find(b'"invocationNum"')
                if _kpos >= 0 and (_kpos == 0 or _raw_b[_kpos - 1] != 92) and _raw_b.find(b'"invocationNum"', _kpos + 15) < 0:
                    _cpos = _raw_b.find(b":", _kpos + 15)
                    if _cpos >= 0:
                        _i = _cpos + 1
                        _n = len(_raw_b)
                        while _i < _n and _raw_b[_i] in (32, 9, 13, 10):
                            _i += 1
                        _j = _i
                        if _j < _n and _raw_b[_j] == 45:
                            _j += 1
                        while _j < _n and 48 <= _raw_b[_j] <= 57:
                            _j += 1
                        if _j > _i and (_j == _n or _raw_b[_j] in (44, 125, 32, 9, 13, 10)):
                            if int(_raw_b[_i:_j]) != 0:
                                sys.exit(0)
            _PRE_RAW_STDIN = _raw_b.decode("utf-8", errors="replace")
            if _raw_b and any(m in _raw_b for m in _AUTOMATED_BYTES):
                import json as _jfast
                _dfast = _jfast.loads(_PRE_RAW_STDIN)
                _PRE_PARSED_DATA = _dfast
                _pfast = (_dfast.get("lastUserInput") if _ag_fast == "antigravity" else _dfast.get("prompt")) or ""
                if any(m.decode("ascii") in _pfast for m in _AUTOMATED_BYTES):
                    sys.exit(0)
        except Exception:
            _PRE_PARSED_DATA = None

import contextlib
import datetime as dt
import hashlib
import importlib
import json
import re
import secrets
import shutil
import subprocess
import threading
import time
import traceback

AUTOMATED = re.compile(r"<task-notification>|\[SYSTEM NOTIFICATION|Subagent hand-back|<side-sessions-event>")

_TOOLS_DIR = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
_MODS = {}


def _mod(name):
    """Lazily import `atlas_lib.<name>` inside active hook branches so fast-path stays <20ms and ImportError is logged (F8)."""
    m = _MODS.get(name)
    if m is None:
        if _TOOLS_DIR not in sys.path:
            sys.path.insert(0, _TOOLS_DIR)
        m = importlib.import_module(f"atlas_lib.{name}")
        _MODS[name] = m
    return m


BRAIN = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
PROBE = bool(os.environ.get("ATLAS_PROBE"))  # set by `atlas.py probe`: run, but change nothing
STATE = os.path.join(BRAIN, "_atlas", "state.json")
CACHE = os.path.join(BRAIN, "_atlas", "cache", "index.sqlite")
ERR_LOG = os.path.join(BRAIN, "_atlas", "cache", "hook_errors.log")
CONFLICTS_FILE = os.path.join(BRAIN, "_atlas", "conflicts.json")
MAX_ERR_LOG_BYTES = 50_000
SKIP_DIRS = {".git", "_secrets", "_archive", "_atlas", "node_modules", "__pycache__", ".obsidian", ".trash"}
TEXT_EXTS = {".md", ".txt"}
MAX_HINTS = 3
MAX_ROUTES = 3
INDEX_BUDGET_S = 2.5   # hooks parse at most this long per call; `atlas.py index` builds the full cache
MAX_DF_SHARE = 0.6
HEAD_BYTES = 16_000
UPDATE_DAYS = 30
PUSH_REMIND_DAYS = 7
PUSH_RETRY_MIN = 15
NAG_MINUTES = 15
LEARN_SUGGEST_TURNS = 20
MAINT_CHANGES = 50
DEFAULTS = {"briefing": "daily", "questions": "per-briefing", "maintenance_days": "7", "reminder": "signals",
            "deadline_days": "30", "overdue_todo_policy": "brief_propose", "daily_log": "on",
            "inbox_cloud": "", "calendar_ics": "", "evening_hour": "18"}
MARKER = re.compile(r"(?mi)^[\s>*_`-]*atlas[\s*_`]*:")
MARKER_LINE = re.compile(r"(?mi)^[\s>*_`-]*atlas[\s*_`]*:[\s*_`]*(.+?)\s*$")
SIGNAL_DO_NOT_STORE = re.compile(
    r"(?i)\b(nicht\s+(?:speichern|merken|aufnehmen|notieren|loggen|ablegen)|"
    r"speicher(?:e)?\s+(?:das\s+|es\s+)?nicht|merk\s+(?:dir\s+)?(?:das\s+|es\s+)?nicht|"
    r"behalt\s+das\s+f[uü]r\s+dich|off\s+the\s+record|"
    r"do\s+not\s+(?:store|save|keep|log|record)|don'?t\s+(?:store|save|keep|log|record))\b"
)
SIGNAL_EXPLICIT = re.compile(
    r"(?i)\b(merk(?:e)?\s+(?:dir|mir|es|das)|speicher(?:e)?(?:\s+(?:mir|dir|das|es|bitte|mal)){1,3}(?:\s+ab)?|"
    r"speicher(?:e)?\s+ab|notier(?:e)?(?:\s+(?:mir|dir|das|es|bitte))?|trag(?:e)?(?:\s+\w+){0,3}\s+ein|vergiss\s+nicht|"
    r"ab jetzt|ab sofort|von nun an|in zukunft|künftig|kuenftig|nie wieder|immer wenn|remember (?:that|this)|"
    r"save (?:this|that)|note (?:that|this)|add (?:this )?to (?:my )?calendar|"
    r"don'?t forget|from now on|going forward|never again)\b")
SIGNAL_CORRECTION = re.compile(
    r"(?i)(^\s*(nein|nee|falsch|no|wrong)\b[\s,.!]|\b(stimmt nicht|ist falsch|war falsch|nicht so|falsch verstanden|"
    r"korrigier|that'?s wrong|not like that|you misunderstood)\b)")
SIGNAL_FACT = re.compile(
    r"(?i)(?:\b\d{1,2}\.\d{1,2}\.20\d{2}\b|\b20\d{2}-\d{2}-\d{2}\b|\b\d{1,2}:\d{2}\s*uhr\b|"
    r"\b(?:diesen|n[aä]chste[n]?|kommenden)\s+(?:montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonntag)\b|"
    r"\b\d+(?:[.,]\d+)?\s*(?:€|eur|euro|usd|\$)\b|"
    r"\b(?:hab(?:e)?\s+(?:heute|gerade|eben)|wir\s+haben\s+(?:heute|gerade|jetzt)|"
    r"termin\s+ist\s+am|kostet\s+jetzt|zahlen\s+jetzt|"
    r"gek[uü]ndigt|unterschrieben|gebucht|gekauft|vereinbart|entschieden|abgeschlossen)\b)"
)
SIGNAL_META_SKIP = re.compile(r"(?i)\b(?:atlas-update|screenshot|thinking\s+path|hook|bugfix|probe|test)\b")
LEARN_HINTS = {
    "explicit": "keep it now where it belongs (`atlas.py where <topic>`; rules/preferences go to howto/ or brain/settings.md) with Stand/verified date",
    "correction": "a correction: fix the page it concerns and keep the lesson in howto/",
    "fact": "capture-first: if this message states a new/updated fact, date, amount, contact, decision, or task status, file it now (`atlas.py where <topic>`) with Stand/verified date and end with `Atlas: <what changed where>`",
}
MAIL_RX = re.compile(
    r"(?i)(?:^|\s)/atlas-mail\b|\b(?:atlas_mail|postf[aä]ch\w*|posteingang\w*|inbox\b|imap\b|"
    r"e?-?mails?(?!-?adresse\w*))\b"
)
TODO_RX = re.compile(
    r"(?i)(?:^|\s)/atlas-(?:calendar|brief)\b"
    r"|\b(?:offene[n]?\s+(?:aufgaben|to-?dos?|tasks?|punkte)"
    r"|meine\s+(?:aufgaben|to-?dos?|termine|fristen|kalender)"
    r"|(?:[oö]ffne|zeig\w*|was\s+steht|schau\w*|check\w*)\s+(?:mir\s+)?(?:in\s+)?(?:meinen?\s+|im\s+)?kalender"
    r"|in\s+den\s+kalender"
    r"|(?:to-?dos?|termine?|appointments?|deadlines?|fristen?)"
    r"|erinner(?:e|st|t)?\s+mich\b|remind\s+me\b"
    r"|(?:ich\s+muss\s+noch|muss\s+ich\s+noch|vergiss\s+nicht|don'?t\s+forget\s+to)\b"
    r"|auf\s+(?:meine|die)\s+(?:to-?do-?)?liste\b"
    r"|(?:leg|trag|stell|pack|setz|schreib|schieb|verschieb|add|create|schedule|move|reschedule|unschedule|park)\w*\b[^.!?\n]{0,45}\b(?:aufgabe\w*|to-?do\w*|task\w*|termin\w*|frist\w*|deadline\w*|backlog)"
    r"|(?:aufgabe\w*|to-?do\w*|task\w*|termin\w*|frist\w*|deadline\w*)\b[^.!?\n]{0,45}\b(?:abhaken|verschieben|schieben|erledigt|anlegen|eintragen|speichern|entparken|streichen|backlog|done|skip|move|unschedule|reschedule))\b"
)


# ---------------------------------------------------------------- small helpers

_STATE_THREAD_LOCK = threading.RLock()
_PROBE_ERRORS = []


@contextlib.contextmanager
def _state_lock():
    """Cross-platform advisory file lock around `state.json` read-modify-write (fail-open)."""
    lock_fh = None
    locked_mode = None
    with _STATE_THREAD_LOCK:
        try:
            state_dir = os.path.dirname(STATE)
            os.makedirs(state_dir, exist_ok=True)
            lock_path = os.path.join(state_dir, "state.lock")
            lock_fh = open(lock_path, "a+b")
            if os.name == "nt":
                import msvcrt
                lock_fh.seek(0)
                if os.path.getsize(lock_path) == 0:
                    lock_fh.write(b"0")
                    lock_fh.flush()
                    lock_fh.seek(0)
                for _ in range(60):
                    try:
                        msvcrt.locking(lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
                        locked_mode = "nt"
                        break
                    except OSError:
                        time.sleep(0.05)
            else:
                import fcntl
                for _ in range(60):
                    try:
                        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked_mode = "posix"
                        break
                    except OSError:
                        time.sleep(0.05)
        except Exception:
            if lock_fh is not None:
                try:
                    lock_fh.close()
                except OSError:
                    pass
                lock_fh = None
        try:
            yield
        finally:
            if lock_fh is not None:
                try:
                    if locked_mode == "nt":
                        import msvcrt
                        lock_fh.seek(0)
                        msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
                    elif locked_mode == "posix":
                        import fcntl
                        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    lock_fh.close()
                except OSError:
                    pass


def _state():
    try:
        with open(STATE, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, sort_keys=True, ensure_ascii=False)
    os.replace(tmp, path)


def _save_state(st):
    if PROBE:
        return
    with _state_lock():
        _save_json(STATE, st)


def update_state(fn):
    """Atomically reload, mutate via `fn(st)`, and persist `state.json` under lock (strict no-op on PROBE)."""
    if PROBE:
        st = _state()
        fn(st)
        return st
    with _state_lock():
        st = _state()
        fn(st)
        _save_json(STATE, st)
        return st


def _now():
    return dt.datetime.now(dt.timezone.utc)


def _now_iso():
    return _now().replace(microsecond=0).isoformat()


def _age_days(iso):
    try:
        then = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if then.tzinfo is None:
            then = then.replace(tzinfo=dt.timezone.utc)
        return (_now() - then).total_seconds() / 86400
    except ValueError:
        return None


def _log_hook_error(where, exc):
    """Append a bounded diagnostic entry atomically to `_atlas/cache/hook_errors.log` (under PROBE: stderr + fail-fast)."""
    try:
        stamp = _now_iso()
        err_msg = str(exc).splitlines()[0].strip() if str(exc) else ""
        header = f"[{stamp}] {where}: {type(exc).__name__}" + (f": {err_msg}" if err_msg else "")
        tb_lines = [ln.rstrip() for ln in traceback.format_exception(type(exc), exc, exc.__traceback__)[-4:]]
        entry = (header[:400] + "\n  " + "\n  ".join(tb_lines)[:1200]).rstrip() + "\n"
        if PROBE:
            _PROBE_ERRORS.append(header[:400])
            try:
                sys.stderr.write(entry)
                sys.stderr.flush()
            except Exception:
                pass
            return
        os.makedirs(os.path.dirname(ERR_LOG), exist_ok=True)
        entry_b = entry.encode("utf-8", errors="replace")[:MAX_ERR_LOG_BYTES]
        old_b = b""
        if os.path.isfile(ERR_LOG):
            try:
                with open(ERR_LOG, "rb") as fh:
                    old_b = fh.read()
            except OSError:
                old_b = b""
        combined = old_b + entry_b
        if len(combined) > MAX_ERR_LOG_BYTES:
            tail = combined[-MAX_ERR_LOG_BYTES:]
            nl = tail.find(b"\n[")
            if nl >= 0:
                combined = tail[nl + 1:]
            else:
                nl2 = tail.find(b"\n")
                combined = tail[nl2 + 1:] if nl2 >= 0 and nl2 + 1 < len(tail) else tail
        tmp = f"{ERR_LOG}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
        with open(tmp, "wb") as fh:
            fh.write(combined[:MAX_ERR_LOG_BYTES])
        os.replace(tmp, ERR_LOG)
    except Exception:
        pass


def _parse_hook_error_groups(max_age_days=1.0, newer_than="", log_path=None):
    """Aggregate hook error log entries within `max_age_days` (and > `newer_than`) by `(where, exc_type)`."""
    path = log_path or ERR_LOG
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return []
    groups = {}
    for line in lines:
        m = re.match(r"^\[([^\]]+)\]\s+(.+)$", line)
        if not m:
            continue
        iso, rest = m.group(1).strip(), m.group(2).strip()
        age = _age_days(iso)
        if age is None or age >= max_age_days:
            continue
        if newer_than and iso <= newer_than:
            continue
        m_det = re.match(r"^([^:\s]+):\s*([^:\s]+)(?::\s*(.*))?$", rest)
        if m_det:
            where, exc_type, msg = m_det.group(1).strip(), m_det.group(2).strip(), (m_det.group(3) or "").strip()
        else:
            where, exc_type, msg = "hook", "Error", rest
        is_timeout = (
            exc_type == "TimeoutExpired"
            or "timeout" in exc_type.lower()
            or "timed out" in msg.lower()
        )
        key = (where, exc_type)
        g = groups.get(key)
        if g is None:
            groups[key] = {
                "where": where,
                "exc_type": exc_type,
                "msg": msg,
                "count": 1,
                "latest_iso": iso,
                "is_timeout": is_timeout,
            }
        else:
            g["count"] += 1
            if iso > g["latest_iso"]:
                g["latest_iso"] = iso
                if msg:
                    g["msg"] = msg
            g["is_timeout"] = g["is_timeout"] and is_timeout
    return sorted(groups.values(), key=lambda g: (1 if g["is_timeout"] else 0, -g["count"], g["where"], g["exc_type"]))


def _err_log_mtime():
    try:
        return float(os.stat(ERR_LOG).st_mtime)
    except OSError:
        return 0.0


def _recent_hook_error(st, include_timeouts=True):
    """Aggregate all fresh (< 24h) unnotified hook errors by `(where, ExcType)`.

    Code exceptions are prioritized ahead of timeouts and reported immediately; transient timeouts are
    reported once they occur >= 3x in 24h (suppressed when `include_timeouts=False`, e.g. inside code projects).
    Output is bounded to top 3 groups and <= 240 chars.
    """
    notified = str((st or {}).get("last_error_notified") or "")
    groups = _parse_hook_error_groups(max_age_days=1.0, newer_than=notified)
    reportable = [g for g in groups if (not g["is_timeout"]) or (include_timeouts and g["count"] >= 3)]
    if not reportable:
        return None
    max_iso = max(g["latest_iso"] for g in reportable)
    parts = []
    for g in reportable[:3]:
        cnt_p = f"{g['count']}x " if g["count"] > 1 else ""
        msg_bit = f" ({g['msg'][:45]})" if g["msg"] else ""
        parts.append(f"{cnt_p}{g['where']}: {g['exc_type']}{msg_bit}")
    if len(reportable) > 3:
        parts.append(f"+{len(reportable) - 3} more")
    summary = "; ".join(parts)
    if len(summary) > 240:
        summary = summary[:237].rstrip() + "..."
    return max_iso, summary


def _root():
    root = _state().get("root")
    return os.path.normpath(root) if root else os.path.dirname(BRAIN)


def _norm_path(p):
    p = os.path.normpath(os.path.expanduser(str(p).strip().strip("\"'")))
    return p.replace("\\", "/").lower() if os.name == "nt" else p


def _norm_text(s):
    s = s.lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    return s.replace("\\", "/")


def resolve(path, root=None):
    """Project paths may be relative to ROOT (`code/shop`, same on every device) or absolute."""
    p = os.path.expanduser(str(path).strip())
    base = root if root else _root()
    return os.path.normpath(p if os.path.isabs(p) or re.match(r"^[A-Za-z]:", p) else os.path.join(base, p))


def _show(rel, cwd):
    """Path for the agent: relative to ROOT when the chat runs there (short), absolute otherwise."""
    root = _root()
    full = os.path.join(BRAIN, rel)
    if cwd and _norm_path(cwd).startswith(_norm_path(root)):
        return os.path.relpath(full, root).replace("\\", "/")
    return full.replace("\\", "/")


def frontmatter(text):
    """Small YAML subset: `key: value`, `key: [a, b]` and `key:` followed by `- item` lines."""
    return _mod("graph_engine").parse_frontmatter(text)


def _as_list(v):
    return [v] if isinstance(v, str) and v else (v or [])


def settings():
    """brain/settings.md frontmatter over the defaults (charter: rhythms and style are the user's to set)."""
    out = dict(DEFAULTS)
    try:
        with open(os.path.join(BRAIN, "settings.md"), encoding="utf-8") as fh:
            fm = frontmatter(fh.read(8000))
    except OSError:
        fm = {}
    for k, v in fm.items():
        if isinstance(v, str):
            out[k] = v
    return out


def _int(v, default):
    try:
        return int(str(v).strip())
    except ValueError:
        return default


def tag_vocab():
    return _mod("graph_engine").load_tag_vocab(BRAIN)


def _git(*args, timeout=10):
    return subprocess.run(["git", "-c", "core.quotePath=false", "-C", BRAIN, *args], capture_output=True, text=True,
                          timeout=timeout, encoding="utf-8", errors="replace")


# ---------------------------------------------------------------- cache

def load_index(budget=None):
    """Cached metadata & graph of every page in SQLite (`_atlas/cache/index.sqlite`).

    Only new or changed files are parsed. With `budget` (seconds) parsing stops in time and the partial cache is saved;
    the next call continues. Corrupt or schema-outdated databases self-heal automatically.
    """
    return _mod("graph_engine").sync_index(BRAIN, budget=budget, db_path=CACHE)


# ---------------------------------------------------------------- output per agent

def emit_context(agent, event, text, persistent=None):
    if not text:
        return
    if agent == "claude":
        name = "SessionStart" if event == "session" else "UserPromptSubmit"
        out = {"hookSpecificOutput": {"hookEventName": name, "additionalContext": text}}
    else:
        out = {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    sys.stdout.write(json.dumps(out))


def emit_continue(agent, reason):
    decision = "block" if agent == "claude" else "continue"
    sys.stdout.write(json.dumps({"decision": decision, "reason": reason}))


# ---------------------------------------------------------------- session & calendar

def _cal_tokens(text):
    return _mod("graph_engine").cal_tokens(text)


def _clean_md_inline(text):
    return _mod("graph_engine").clean_md_inline(text)


def _parse_cal_line(raw, rel, today, default_kind="deadline"):
    it = _mod("cal_engine").parse_timeline_line(raw, rel=rel, line_no=0, today=today, default_kind=default_kind, expand_yearly=True)
    if not it:
        return None
    return {
        "start": it["start_date"], "end": it["end_date"], "delta": it["delta"], "status": it["status"],
        "time": it["time"], "kind": it["kind"], "subkind": it["subkind"], "what": it["what"], "rel": rel,
        "yearly": it["yearly"], "sync_id": it["sync_id"], "local_only": it["is_local"], "force_sync": it["force_sync"],
    }


def calendar_items(idx, days=30, past_days=3650, include_done=False):
    return _mod("graph_engine").collect_calendar_items(BRAIN, idx, _parse_cal_line, days=days, past_days=past_days, include_done=include_done)


def open_todos(include_done=False):
    return _mod("graph_engine").collect_open_todos(BRAIN, _mod("cal_sync").strip_sync_comment, include_done=include_done)


def parse_workout_spec(what_text, subkind="cycling", ftp_watts=275, sport=None):
    return _mod("workout_dsl").parse_workout_spec(what_text, subkind=subkind, ftp_watts=ftp_watts, sport=sport)


def compile_zwo_xml(spec_or_title, description="", parsed_spec=None, date_str="", ftp_watts=275, ftp=None, author="Atlas Coach"):
    return _mod("workout_dsl").compile_zwo_xml(
        spec_or_title, description=description, parsed_spec=parsed_spec,
        date_str=date_str, ftp_watts=ftp_watts, ftp=ftp, author=author,
    )


def compute_goals_hash(cal_items=None):
    if cal_items is None:
        try:
            cal_items = calendar_items(load_index(budget=INDEX_BUDGET_S), days=365, past_days=14, include_done=True)
        except Exception as exc:
            _log_hook_error("coach.goals_hash", exc)
            cal_items = []
    return _mod("workout_dsl").compute_goals_hash(cal_items=cal_items)


def parse_macro_plan(cal_items=None):
    if cal_items is None:
        try:
            cal_items = calendar_items(load_index(budget=INDEX_BUDGET_S), days=365, past_days=14, include_done=True)
        except Exception as exc:
            _log_hook_error("coach.macro_plan_cal", exc)
            cal_items = []
    return _mod("workout_dsl").parse_macro_plan(BRAIN, cal_items=cal_items)


def load_coach_state():
    return _mod("workout_dsl").load_coach_state(BRAIN)


def _extract_coach_context(idx, cal_items=None):
    if cal_items is None:
        try:
            cal_items = calendar_items(idx, days=365, past_days=14, include_done=True)
        except Exception as exc:
            _log_hook_error("coach.extract_cal", exc)
            cal_items = []
    return _mod("workout_dsl").extract_coach_context(BRAIN, idx, cal_items=cal_items, log_err_fn=_log_hook_error)


def deadlines(idx, days=30):
    today = dt.date.today()
    out = []
    for it in calendar_items(idx, days=days, past_days=3650, include_done=False):
        if it["delta"] < 0 and it["kind"] not in ("todo", "deadline"):
            continue
        when = today if it["start"] <= today <= it["end"] else it["start"]
        prefix = ""
        if it["rel"].startswith("calendar/") and it["kind"] != "deadline":
            k = f"{it['kind']}:{it['subkind']}" if it["subkind"] else it["kind"]
            prefix = f"[{k}] "
        if it["time"]:
            prefix = f"{it['time']} {prefix}"
        if it["start"] != it["end"]:
            prefix = f"({it['start'].isoformat()}..{it['end'].isoformat()}) {prefix}"
        out.append((when, it["delta"], (prefix + it["what"]).strip(), it["rel"]))
    return sorted(out)


def actionable_tasks(idx=None, include_upcoming_days=0):
    if idx is None:
        idx = load_index(budget=INDEX_BUDGET_S)
    dated = calendar_items(idx, days=max(0, int(include_upcoming_days or 0)), past_days=3650, include_done=False)
    return _mod("graph_engine").collect_actionable_tasks(dated, open_todos(include_done=False))


def ensure_oauth_server(start_server=False):
    """Ensure the headless loopback OAuth callback helper runs on `http://127.0.0.1:<port>` and return its base URL."""
    cache_dir = os.path.dirname(CACHE)
    return _mod("cal_engine").ensure_oauth_server(
        cache_dir,
        start_server=start_server,
        probe=PROBE,
        tools_dir=_TOOLS_DIR,
    )


def last_mark(kind):
    """(date, commit) of the newest commit `atlas: <kind>` (shared by all devices through Git), else None."""
    res = _git("log", "-1", "--format=%cI %H", f"--grep=^atlas: {kind}")
    out = res.stdout.strip().split()
    return (out[0], out[1]) if res.returncode == 0 and len(out) == 2 else None


def maintenance_due(s):
    mark = last_mark("maintenance")
    if mark:
        age = _age_days(mark[0]) or 0
        changed = len(_git("diff", "--name-only", f"{mark[1]}..HEAD").stdout.split())
    else:
        first = _git("log", "--reverse", "--format=%cI").stdout.split()
        age, changed = (_age_days(first[0]) or 0) if first else 0, 0
    due = age >= _int(s.get("maintenance_days"), 7) or changed >= MAINT_CHANGES
    return due, int(age), changed


OFFLINE_ERR_RX = re.compile(
    r"(?i)(could not resolve host|unable to access|network is unreachable|connection refused|"
    r"connection timed out|operation timed out|timed out|temporary failure|no route to host|"
    r"failed to connect|ssh: connect to host|could not read from remote repository|"
    r"does not appear to be a git repository)"
)
CONFLICT_ERR_RX = re.compile(r"(?i)(\bconflict\b|could not apply|merge conflict|unmerged files)")


def pull():
    """Multi-device: fetch the newest brain before the chat starts.

    Offline / DNS / unreachable remotes fail silently; real rebase/merge conflicts abort cleanly and notify.
    Guards against `.git/index.lock` collisions and surfaces a concise 1-line git error on real failures.
    """
    git_dir = os.path.join(BRAIN, ".git")
    if not os.path.isdir(git_dir) or not _git("remote").stdout.strip():
        return ""
    idx_lock = os.path.join(git_dir, "index.lock")
    if os.path.exists(idx_lock):
        try:
            lock_age = time.time() - os.path.getmtime(idx_lock)
        except OSError:
            lock_age = 0.0
        if lock_age < 60.0:
            return ""
        return "Sync: brain/.git/index.lock appears stale (>60s) — verify no git process is running, then remove it."
    if _git("status", "--porcelain").stdout.strip():
        _git("add", "-A")
        _git("commit", "-q", "-m", "atlas: auto-commit before pull")
    try:
        res = _git("pull", "-q", "--rebase", timeout=8)
    except subprocess.TimeoutExpired:
        return ""
    if res.returncode == 0:
        return ""
    err_out = f"{res.stderr or ''}\n{res.stdout or ''}"
    err_line = next((l.strip() for l in err_out.splitlines() if l.strip()), "")[:140]
    in_rebase = (
        os.path.exists(os.path.join(git_dir, "rebase-merge"))
        or os.path.exists(os.path.join(git_dir, "rebase-apply"))
    )
    if in_rebase or CONFLICT_ERR_RX.search(err_out):
        _git("rebase", "--abort")
        return ("Sync: pulling the brain from its remote hit a merge conflict (rebase aborted cleanly; local files "
                "untouched). Tell the user and resolve it with them (git -C brain pull --rebase).")
    if OFFLINE_ERR_RX.search(err_out):
        return ""
    _git("rebase", "--abort")
    detail = f" ({err_line})" if err_line else ""
    return (f"Sync: pulling the brain from its remote failed{detail}. Tell the user; if it is a conflict, "
            "resolve it with them (git -C brain pull --rebase).")


def foreign_items(root, user_home=None):
    """Rules, skills and text that Antigravity's /learn (or anyone) put outside Atlas. Charter: one brain."""
    out = []
    skills = set()
    for base in (os.path.join(BRAIN, "_atlas", "skills"), os.path.join(BRAIN, "skills")):
        if os.path.isdir(base):
            skills |= set(os.listdir(base))
    places = [(os.path.join(root, ".agents", "rules"), "rule", False),
              (os.path.join(root, ".agents", "skills"), "skill", False)]
    files = [(os.path.join(root, "GEMINI.md"), False), (os.path.join(root, "AGENTS.md"), False)]
    if user_home:
        g = os.path.join(user_home, ".gemini")
        places += [(os.path.join(g, "config", "rules"), "rule", True), (os.path.join(g, "config", "skills"), "skill", True)]
        files += [(os.path.join(g, "AGENTS.md"), True), (os.path.join(g, "GEMINI.md"), True)]
    for folder, kind, glob in places:
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if kind == "rule" and name.endswith(".md") and not name.startswith("atlas-"):
                out.append({"kind": "rule", "path": os.path.join(folder, name), "global": glob})
            elif kind == "skill" and os.path.isdir(os.path.join(folder, name)) and name not in skills:
                out.append({"kind": "skill", "path": os.path.join(folder, name), "global": glob})
    for path, glob in files:
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            continue
        a, b = "<!-- atlas:start -->", "<!-- atlas:end -->"
        rest = (text[: text.index(a)] + text[text.index(b) + len(b):]) if a in text and b in text else text
        if rest.strip():
            out.append({"kind": "text", "path": path, "global": glob})
    st = _state()
    ignored = set(st.get("adopt_ignored", []))
    snapshot = set(st.get("gemini_snapshot", []))
    return [i for i in out if os.path.normcase(i["path"]) not in ignored
            and not (i["global"] and os.path.normcase(i["path"]) in snapshot)]


def _spawn_detached_coach_sync(root_dir):
    """Fire-and-forget `atlas.py pulse --job coach-sync --execute` with lockfile dedup so SessionStart never stalls 8s."""
    lock_path = os.path.join(os.path.dirname(CACHE), "warmup_coach_sync.lock")
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    if os.path.isfile(lock_path):
        try:
            if (time.time() - os.path.getmtime(lock_path)) < 600.0:
                return False
        except OSError:
            pass
    try:
        with open(lock_path, "w", encoding="utf-8") as fh:
            fh.write(f"{os.getpid()} {_now_iso()}\n")
    except OSError:
        return False
    atlas_py = os.path.join(_TOOLS_DIR, "atlas.py")
    cmd = [sys.executable, "-I", "-B", atlas_py, "--root", root_dir, "pulse", "--job", "coach-sync", "--execute"]
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "close_fds": True}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    else:
        kw["start_new_session"] = True
    subprocess.Popen(cmd, **kw)
    return True


def session_warmup(cwd, session):
    """Warm up git remote & SQLite index on Antigravity `SessionStart` without burning daily state or stalling."""
    st_snap = _state()
    try:
        msg = pull()
    except Exception as exc:
        _log_hook_error("warmup.pull", exc)
        msg = ""
    load_index(budget=INDEX_BUDGET_S)
    try:
        conn_w = _mod("coach_connectors").connector_status_summary(BRAIN)
        if conn_w.get("strava_connected") or conn_w.get("garmin_connected") or conn_w.get("google_health_connected"):
            last_s = st_snap.get("last_strava_sync")
            age_d = _age_days(last_s) if last_s else None
            age_m = (age_d * 1440.0) if age_d is not None else 9999.0
            if age_m >= 60.0:
                _spawn_detached_coach_sync(_root())
    except Exception as exc:
        _log_hook_error("warmup.coach_sync", exc)

    def _mut(cur):
        if msg:
            prev = cur.get("pending_pull_msg", "")
            cur["pending_pull_msg"] = (prev + "\n" + msg).strip() if prev and msg not in prev else (msg or prev)
        if session:
            _session(cur, session)["warmed_at"] = _now_iso()
        cur["last_hook_run"] = _now_iso()

    st_saved = update_state(_mut)
    if not PROBE:
        _sync_antigravity_router(st_saved)
    sys.stdout.write("{}")


def _weekly_brief_due(last_str):
    if not last_str:
        return True
    try:
        return (dt.date.today() - dt.date.fromisoformat(str(last_str)[:10])).days >= 7
    except ValueError:
        return True


def session_text(cwd, session, skip_pull=False):
    s = settings()
    st = _state()
    lines = ["Atlas · ok"]
    err_notified = ""
    err_mtime = _err_log_mtime()
    popped_pending = ""
    set_briefing = ""
    set_evening = ""
    set_weekly = ""
    fresh_err = _recent_hook_error(st)
    if fresh_err:
        err_iso, err_sum = fresh_err
        lines.append(
            f"Hook warning (recent logged error in _atlas/cache/hook_errors.log — tell the user in 1 line): {err_sum}"
        )
        if not PROBE:
            err_notified = err_iso
    if PROBE:
        msg = ""
    elif skip_pull:
        popped_pending = st.get("pending_pull_msg", "")
        msg = popped_pending
    else:
        try:
            msg = pull()
        except Exception as exc:
            _log_hook_error("session.pull", exc)
            msg = ""
        popped_pending = st.get("pending_pull_msg", "")
        if popped_pending and popped_pending not in msg:
            msg = (popped_pending + "\n" + msg).strip()
    if msg:
        lines.append(msg)
    idx = load_index(budget=INDEX_BUDGET_S)
    today = dt.date.today().isoformat()
    horizon_days = _int(s.get("deadline_days"), 30)
    due = deadlines(idx, days=horizon_days)
    mode = s.get("briefing", "daily")
    last = st.get("last_briefing", "")
    brief = (mode == "daily" and last != today) or (mode == "weekly" and _weekly_brief_due(last))
    if brief:
        set_briefing = today
        parts = []
        todo_policy = str(s.get("overdue_todo_policy", "brief_propose") or "brief_propose").strip().lower()
        if todo_policy == "rollover_today" and not PROBE:
            try:
                rr = _mod("cal_engine").rollover_overdue_todos_in_brain(BRAIN)
                if rr.get("moved"):
                    idx = load_index(budget=INDEX_BUDGET_S)
                    due = deadlines(idx, days=horizon_days)
                    parts.append(
                        f"Overdue rollover (policy=rollover_today): moved {len(rr['moved'])} open [todo](s) to {today} "
                        "(original dates kept as `(orig YYYY-MM-DD)`; hard [deadline]s untouched)."
                    )
                    try:
                        cs_m = _mod("cal_sync")
                        if cs_m.get_sync_ui_summary(BRAIN).get("enabled"):
                            cs_m.auto_push_on_stop(BRAIN, timeout=4.0)
                    except Exception as p_exc:
                        _log_hook_error("session.rollover_push", p_exc)
            except Exception as exc:
                _log_hook_error("session.rollover_todos", exc)
        tasks = actionable_tasks(idx, include_upcoming_days=0)
        shown_task_keys = set()
        if tasks:
            top_tasks = tasks[:5]
            t_lines = []
            for t in top_tasks:
                shown_task_keys.add((t["date"], t["what"].lower()))
                loc = f"{_show(t['rel'], cwd)}:{t['line']}" if t["line"] else _show(t["rel"], cwd)
                k_tag = "[deadline] " if t["kind"] == "deadline" else ""
                t_lines.append(f"  {t['num']}. [{t['badge']}] {k_tag}{t['what']}  [{loc}]")
            extra_note = f" (+{len(tasks) - len(top_tasks)} more open)" if len(tasks) > len(top_tasks) else ""
            tools_py = _show("_atlas/tools/atlas.py", cwd)
            py = _py_cmd()
            has_overdue_todo = any(t["kind"] == "todo" and t.get("overdue_days", 0) > 0 for t in top_tasks)
            has_stale = any(t.get("stale") for t in top_tasks)
            has_overdue_dead = any(t["kind"] == "deadline" and t.get("overdue_days", 0) > 0 for t in top_tasks)
            if todo_policy == "manual":
                triage_hint = (
                    f"once today — list numbered in the user's language (policy=manual; apply replies via "
                    f"`{py} -I {tools_py} todo done|move|unschedule|skip ...`)"
                )
            else:
                free_hint = ""
                if has_overdue_todo:
                    try:
                        free_days = _mod("cal_engine").suggest_free_days(
                            calendar_items(idx, days=10, past_days=0, include_done=False),
                            horizon_days=7,
                            count=2,
                        )
                        if free_days:
                            free_hint = " Suggested light/free days: " + ", ".join(
                                f"{d['date']} ({d['weekday']})" for d in free_days
                            ) + "."
                    except Exception as exc:
                        _log_hook_error("session.suggest_free_days", exc)
                stale_bit = (
                    " For STALE (>=7d) [todo] items, proactively offer 4 options: done, move to a suggested free day, "
                    "`unschedule` (park in undated backlog & clear calendar clutter), or skip."
                    if has_stale else ""
                )
                dead_bit = (
                    " Never auto-reschedule hard [deadline] items — ask if done or if a new official deadline applies."
                    if has_overdue_dead else ""
                )
                triage_hint = (
                    f"once today — list numbered in the user's language; propose concrete reschedule dates for overdue [todo]s "
                    f"without moving silently, and offer quick triage: check off [abhaken/done], reschedule [verschieben/move], "
                    f"park in backlog [unschedule], or tackle now [jetzt angehen].{free_hint}{stale_bit}{dead_bit} "
                    f"Apply replies via `{py} -I {tools_py} todo done|move|unschedule|skip ...`"
                )
            parts.append(f"Task check-in{extra_note} ({triage_hint}):\n" + "\n".join(t_lines))
        cal_upcoming = []
        for when, delta, what, rel in due:
            if delta < 0:
                continue
            clean_w = _clean_md_inline(re.sub(r"^(?:\([^)]+\)\s+)?(?:\d{1,2}:\d{2}(?:-\d{1,2}:\d{2})?\s+)?(?:\[[a-zA-Z0-9_:-]+\]\s+)?", "", what))
            if delta == 0 and (when.isoformat(), clean_w.lower()) in shown_task_keys:
                continue
            tag = "today" if delta == 0 else f"in {delta} d"
            cal_upcoming.append(f"- {when.isoformat()} ({tag}): {what or '(no note)'}  [{_show(rel, cwd)}]")
            if len(cal_upcoming) >= 6:
                break
        if cal_upcoming:
            parts.append("Calendar & deadlines:\n" + "\n".join(cal_upcoming))
        try:
            cs_ui = _mod("cal_sync").get_sync_ui_summary(BRAIN)
            if cs_ui.get("enabled"):
                cs_bits = []
                if cs_ui.get("open_conflicts"):
                    cs_bits.append(f"{cs_ui['open_conflicts']} open conflict(s) (`atlas.py cal conflicts`)")
                if cs_ui.get("auth_warnings"):
                    cs_bits.append(f"auth renew needed: {', '.join(cs_ui['auth_warnings'])} (`atlas.py cal auth`)")
                if cs_bits:
                    parts.append("Calendar sync notice: " + " | ".join(cs_bits))
        except Exception as exc:
            _log_hook_error("session.cal_sync_status", exc)
        try:
            if "coach" in st.get("modules", []) or os.path.isdir(os.path.join(BRAIN, "coach")):
                c_state = load_coach_state()
                c_cal = calendar_items(idx, days=7, past_days=3, include_done=True)
                today_wo = [w for w in c_cal if w.get("kind") == "workout" and w.get("status") == "open" and w.get("delta") == 0]
                missed_wo = [w for w in c_cal if w.get("kind") == "workout" and w.get("status") == "open" and -3 <= w.get("delta", 0) < 0]
                coach_bits = []
                if today_wo:
                    coach_bits.append(f"Today's workout: {today_wo[0].get('what', 'Session')}")
                if missed_wo:
                    m0 = missed_wo[-1]
                    coach_bits.append(f"Missed/unmarked workout on {m0['start'].isoformat()} ('{m0.get('what', 'Workout')}') — ask why & adapt")
                pend = c_state.get("pending_feedback", [])
                if pend:
                    p0 = pend[0]
                    np_bit = f", NP {p0.get('np_w')}W" if p0.get("np_w") else ""
                    coach_bits.append(f"Session '{p0.get('name', 'Workout')}' on {p0.get('date')} ({p0.get('duration_min', 0)}m{np_bit}) has no feedback note yet -> ask 1 short question & save via `atlas.py coach note --date {p0.get('date')} --text \"...\"`")
                gh_st = _mod("coach_connectors").google_health_token_status(BRAIN)
                if gh_st.get("needs_renew"):
                    coach_bits.append("Google Health Token erneuern (`atlas.py coach auth-google-health --renew`)")
                if coach_bits:
                    parts.append("Coach pulse: " + " | ".join(coach_bits) + ".")
        except Exception as exc:
            _log_hook_error("session.coach", exc)
        try:
            open_conf = _mod("graph_engine").open_conflicts(BRAIN, CONFLICTS_FILE)
        except Exception as exc:
            _log_hook_error("session.open_conflicts", exc)
            open_conf = []
        if open_conf:
            c_preview = "; ".join(f"[{c.get('id')}] {c.get('summary')}" for c in open_conf[:3])
            parts.append(f"Conflicts ({len(open_conf)} open in _atlas/conflicts.json): {c_preview}. "
                         "Resolve with the user (`atlas.py conflicts`).")
        inbox = os.path.join(BRAIN, "inbox")
        waiting = [f for f in os.listdir(inbox) if not f.startswith(".") and f.lower() != "readme.md"] \
            if os.path.isdir(inbox) else []
        cloud = s.get("inbox_cloud", "").strip()
        cloud_waiting = [f for f in os.listdir(os.path.expanduser(cloud)) if not f.startswith(".")] \
            if cloud and os.path.isdir(os.path.expanduser(cloud)) else []
        if waiting or cloud_waiting:
            parts.append(f"Inbox: {len(waiting)} item(s) in brain/inbox"
                         + (f", {len(cloud_waiting)} in the cloud inbox {cloud}" if cloud_waiting else "")
                         + ". Offer /atlas-sort.")
        mdue, mage, mchanged = maintenance_due(s)
        if mdue:
            parts.append(f"Maintenance due ({mage} d, {mchanged} pages changed): after the user's first request run "
                         "/atlas-maintain (in the atlas-maintainer subagent), report in at most 3 lines.")
        upd = last_mark("update-check")
        if not upd or (_age_days(upd[0]) or 0) > UPDATE_DAYS:
            parts.append("Update check is due: offer /atlas-update.")
        if st.get("remote"):
            pushed = _age_days(st["last_push"]) if st.get("last_push") else None
            if pushed is None or pushed > PUSH_REMIND_DAYS:
                parts.append(f"Backup: last push of the brain is older than {PUSH_REMIND_DAYS} days.")
        try:
            foreign = foreign_items(_root(), os.path.expanduser("~"))
        except Exception as exc:
            _log_hook_error("session.foreign_items", exc)
            foreign = []
        if foreign:
            parts.append(f"{len(foreign)} rule/skill/text item(s) outside Atlas (e.g. from Antigravity /learn): "
                         "offer `atlas.py adopt` to move them into the brain.")
        if s.get("questions") == "per-briefing":
            parts.append("Question: ask the user one short question about a real gap that matters now (a missing "
                         "notice period, an unknown contact); skip it if nothing matters. Settings may turn this off.")
        lines.append("Atlas briefing (first chat today): give a concise daily briefing (with the numbered task check-in "
                     "if tasks are open), then handle the user's request right away."
                     + ("\n" + "\n".join(parts) if parts else "\nNothing pending; say so in one line."))
    else:
        urgent = [d for d in due if d[1] <= 0]
        if urgent:
            def _cap_u(w, what, rel):
                txt = f"{w.isoformat()} {what} [{_show(rel, cwd)}]"
                return (txt[:117].rstrip() + "...") if len(txt) > 120 else txt
            more_u = f" (+{len(urgent) - 5} more — run `atlas.py todo`)" if len(urgent) > 5 else ""
            lines.append("Due today/overdue (mention if due today, relevant, or when the user only sends a bare greeting like 'moin'): " + "; ".join(
                _cap_u(w, what, rel) for w, _d, what, rel in urgent[:5]) + more_u)
    hour = dt.datetime.now().hour
    if s.get("questions") == "evening-3" and hour >= _int(s.get("evening_hour"), 18) and st.get("last_evening") != today:
        set_evening = today
        lines.append("Evening (settings): offer the user three short diary questions; keep the answers in "
                     f"journal/{today[:4]}/{today}.md and anything lasting on its page.")
    if s.get("questions") == "weekly-session" and (_age_days(st.get("last_weekly", "1970-01-01T00:00:00+00:00"))
                                                   or 99) >= 7:
        set_weekly = _now_iso()
        lines.append("Weekly session (settings): offer a short /atlas-interview round today.")
    if not PROBE:  # `atlas.py probe` must not use up the day's briefing
        def _mut_session(cur):
            if err_notified:
                cur["last_error_notified"] = err_notified
            if err_mtime > float(cur.get("last_error_log_mtime") or 0.0):
                cur["last_error_log_mtime"] = err_mtime
            if popped_pending and cur.get("pending_pull_msg") == popped_pending:
                cur.pop("pending_pull_msg", None)
            if set_briefing:
                cur["last_briefing"] = set_briefing
            if set_evening:
                cur["last_evening"] = set_evening
            if set_weekly:
                cur["last_weekly"] = set_weekly
            if session:
                _session(cur, session)["session_injected"] = today
            cur["last_hook_run"] = _now_iso()
        st_saved = update_state(_mut_session)
        _sync_antigravity_router(st_saved)
    return "\n".join(lines)


def _sync_antigravity_router(st):
    """Fallback when file includes do not work for Antigravity: keep a copy of the router between markers (atomic)."""
    raw_targets = st.get("antigravity_router_copy")
    if isinstance(raw_targets, dict):
        targets = [p for p in raw_targets.values() if isinstance(p, str) and p]
    elif isinstance(raw_targets, str) and raw_targets:
        targets = [raw_targets]
    else:
        targets = []
    if not targets:
        return
    try:
        with open(os.path.join(BRAIN, "ROUTER.md"), encoding="utf-8") as fh:
            router = fh.read().strip()
    except OSError:
        return
    start, end = "<!-- atlas:router:start -->", "<!-- atlas:router:end -->"
    for target in targets:
        if not os.path.isfile(target):
            continue
        try:
            with open(target, encoding="utf-8") as fh:
                current = fh.read()
        except OSError:
            continue
        if start not in current or end not in current:
            continue
        new = current[: current.index(start)] + f"{start}\n{router}\n{end}" + current[current.index(end) + len(end):]
        if new != current:
            tmp = f"{target}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
            try:
                with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(new)
                os.replace(tmp, target)
            except OSError:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass


# ---------------------------------------------------------------- prompt: routing

def projects(idx):
    return _mod("graph_engine").list_projects(idx, _root())


def route(prompt, cwd, idx):
    return _mod("graph_engine").route_projects(prompt, cwd, idx, _root(), max_routes=MAX_ROUTES)


# ---------------------------------------------------------------- prompt: knowledge hints

def _py_cmd():
    if os.name != "nt" and shutil.which("python3") and not shutil.which("python"):
        return "python3"
    return "python"


def _vocab(idx, skip_pages):
    return _mod("graph_engine").build_entity_vocab(idx, skip_pages)


def _session(st, session):
    sessions = st.setdefault("sessions", {})
    s = sessions.setdefault(session or "unknown", {})
    s["t"] = _now_iso()
    if len(sessions) > 200:
        for old in sorted(sessions, key=lambda k: sessions[k].get("t", ""))[:-200]:
            sessions.pop(old, None)
    return s


def detect_coach_mode(prompt, idx=None):
    """Return (mode, reason, macro_info) when prompt requests the Sport-Coach, else (None, '', None)."""
    mode, why = _mod("workout_dsl").classify_coach_prompt(prompt)
    if not mode:
        return None, "", None
    return mode, why, parse_macro_plan()


def _detect_user_extensions(prompt):
    return _mod("graph_engine").detect_user_extensions(BRAIN, prompt)


def prompt_text(prompt, cwd, session):
    ge = _mod("graph_engine")
    idx = load_index(budget=INDEX_BUDGET_S)
    st = _state()
    sess = dict(st.get("sessions", {}).get(session or "unknown", {}))
    lines = []
    new_routed = []
    new_project = ""
    clear_project = False
    new_coach_mode = ""
    new_coach_idle = None
    clear_coach_mode = False
    new_signal = ""
    err_notified = ""
    err_mtime_seen = 0.0

    # 1. Explicit privacy opt-out (`do-not-store` overrides all capture/learning nudges for this turn)
    do_not_store = bool(SIGNAL_DO_NOT_STORE.search(prompt))
    if do_not_store:
        lines.append(
            "Atlas privacy guard (do-not-store): Do NOT store the facts or content of this message in brain/ or journal/; "
            "only record a general 'never store <topic>' rule in howto/ if requested."
        )

    # 2. Project routing (Charter §1.1 & §1.5: inside a project, step back and act like a normal coding agent)
    routes = route(prompt, cwd, idx)
    seen = set(sess.get("routed", []))
    root = _root()
    for p, why in routes:
        if p["slug"] in seen:
            continue
        where = ", ".join((os.path.relpath(x, root).replace("\\", "/") if _norm_path(x).startswith(_norm_path(root) + "/")
                           and cwd and _norm_path(cwd).startswith(_norm_path(root)) else x.replace("\\", "/"))
                          for x in p["resolved"]) or "no folder"
        proj_neighbors = [
            _show(n_rel, cwd)
            for n_rel, _sc, _via, _k in ge.expand_1hop_neighbors(
                BRAIN, [p["page"]], skip_pages={p["page"]}, max_neighbors=2, db_path=CACHE
            )
            if not n_rel.startswith(("journal/", "_")) and not ge.is_folder_hub(n_rel)
        ][:2]
        linked_ctx = f" Linked brain context (open only if needed): {', '.join(proj_neighbors)}." if proj_neighbors else ""
        lines.append(f"Atlas route -> project '{p['title']}' ({why}). Read {_show(p['page'], cwd)} first, then the "
                     f"repository's own agent files in {where} (CLAUDE.md, AGENTS.md, GEMINI.md, .claude/rules, "
                     f".agents/rules) once; after that work there like a normal coding agent.{linked_ctx}")
        seen.add(p["slug"])
        new_routed.append(p["slug"])
        new_project = p["slug"]

    explicit_atlas_cmd = bool(re.search(r"(?i)(?:^|\s)/atlas-[a-z-]+", prompt))
    cwd_is_root = bool(cwd) and (_norm_path(cwd).rstrip("/") == _norm_path(root).rstrip("/"))
    wdsl = _mod("workout_dsl")
    unstick_life_rx = re.compile(
        r"(?i)(?:^|\s)/atlas-[a-z-]+|\b(?:meine[rn]?\s+(?:offenen?\s+)?(?:to-?dos?|aufgaben|termine|fristen|kalender|e?-?mails?|mails|postf[aä]ch\w*|posteingang)|"
        r"(?:zeig\w*|check\w*|pr[uü]f\w*|fasse?)\s+(?:mir\s+)?(?:bitte\s+)?(?:meine[rn]?\s+)?(?:offenen?\s+)?(?:to-?dos?|aufgaben|termine|kalender|e?-?mails?|mails|posteingang)|"
        r"was\s+steht\s+(?:heute|morgen|diese\s+woche|an))\b"
    )
    strong_life_domain = bool(
        explicit_atlas_cmd
        or wdsl.is_explicit_coach(prompt)
        or (wdsl.classify_coach_prompt(prompt)[0] in ("macro", "plan-14d", "dna", "daily"))
        or unstick_life_rx.search(prompt)
    )
    if sess.get("project") and not routes and cwd_is_root and strong_life_domain:
        clear_project = True
    in_project = bool(new_project or (sess.get("project") and not clear_project)) and not explicit_atlas_cmd

    # 2b. O(1) `mtime` fast-check for newly logged hook errors starting from Turn 2 (F6a, < 0.05 ms).
    # Charter §1.5: inside a code project (`in_project=True`), suppress transient sync timeouts but still surface code crashes.
    cur_err_mtime = _err_log_mtime()
    last_err_mtime = float(st.get("last_error_log_mtime") or 0.0)
    if cur_err_mtime > last_err_mtime:
        err_mtime_seen = cur_err_mtime
        fresh_err = _recent_hook_error(st, include_timeouts=not in_project)
        if fresh_err:
            err_iso, err_sum = fresh_err
            lines.append(
                f"Hook warning (recent logged error in _atlas/cache/hook_errors.log — tell the user in 1 line): {err_sum}"
            )
            if not PROBE:
                err_notified = err_iso

    # 3. Domain & user-extension routers (Coach, Mail, Tasks/Calendar, Custom Skills — only outside code-project mode)
    tools_py = _show("_atlas/tools/atlas.py", cwd)
    py = _py_cmd()
    if in_project or routes:
        if sess.get("coach_mode"):
            clear_coach_mode = True
    else:
        coach_enabled = (
            "coach" in st.get("modules", [])
            or os.path.isdir(os.path.join(BRAIN, "coach"))
            or os.path.isfile(os.path.join(BRAIN, "_atlas", "procedures", "coach.md"))
        )
        c_mode = None
        if coach_enabled or wdsl.is_explicit_coach(prompt):
            c_mode, c_why, c_macro = detect_coach_mode(prompt, idx)
            if c_mode:
                stale_note = ""
                if c_macro and c_macro.get("stale") and c_mode in ("plan-14d", "macro"):
                    stale_note = f" Macro plan is STALE ({c_macro.get('stale_reason')}) -> update brain/coach/macro-plan.md FIRST before writing 14d workouts."
                depth_flag = " --depth pro" if (c_mode == "dna" or _mod("coach_engine").PRO_QUERY_RX.search(prompt)) else ""
                lines.append(
                    f"Atlas coach -> mode '{c_mode}' ({c_why}). Run `{py} -I {tools_py} coach context --mode {c_mode}{depth_flag}` "
                    f"and follow {_show('_atlas/procedures/coach.md', cwd)}.{stale_note}"
                )
                new_coach_mode = c_mode
                new_coach_idle = 0
            elif sess.get("coach_mode"):
                if MAIL_RX.search(prompt) or TODO_RX.search(prompt):
                    clear_coach_mode = True
                else:
                    idle_next = int(sess.get("coach_turns_idle") or 0) + 1
                    if idle_next >= 3:
                        clear_coach_mode = True
                    else:
                        new_coach_idle = idle_next
                        lines.append(
                            f"Atlas coach (active session follow-up): Persist any athlete answers/biometrics immediately in "
                            f"`brain/coach/{{profile,playbook}}.md` or via `{py} -I {tools_py} coach note ... --execute`; "
                            f"use `{py} -I {tools_py} coach history|compare|inspect|push` on demand and keep asking 1-2 sharp coach questions."
                        )
        if not c_mode and MAIL_RX.search(prompt):
            mail_proc = _show("_atlas/procedures/mail.md", cwd)
            user_mail_sk = os.path.join(BRAIN, "skills", "atlas-mail", "SKILL.md")
            overlay_bit = f" + {_show('skills/atlas-mail/SKILL.md', cwd)}" if os.path.isfile(user_mail_sk) else ""
            lines.append(
                f"Atlas mail -> Run `{py} -I {tools_py} mail accounts|list|search|read ...` and follow {mail_proc}{overlay_bit}."
            )
        if not c_mode and TODO_RX.search(prompt):
            sync_extra = ""
            try:
                if _mod("cal_sync").get_sync_ui_summary(BRAIN).get("enabled"):
                    sync_extra = f" | Calendar Sync/FreeBusy/Invites: `{py} -I {tools_py} cal status|freebusy|show|create|rsvp|conflicts|sync`."
            except Exception as exc:
                _log_hook_error("prompt.cal_sync_summary", exc)
            lines.append(
                f"Atlas tasks/calendar -> Use `{py} -I {tools_py} todo` (`list|done|move|unschedule|skip|add \"<text>\" [--to YYYY-MM-DD] [--time HH:MM] [--kind event|todo|deadline|blocked|goal]`) or `{py} -I {tools_py} calendar`.{sync_extra}"
            )
        # Zero-token incremental external calendar auto-pull (Google + Apple iCloud/CalDAV; TTL 60s urgent, else 15m; 2s fail-open)
        if not PROBE:
            try:
                is_cal_urgent = bool(
                    c_mode
                    or TODO_RX.search(prompt)
                    or re.search(r"(?i)\b(kalender|calendar|termin|meeting|frei|freebusy|slot|woche|morgen|heute|briefing|sync|einlad|rsvp|google\s*meet|icloud|apple\s*cal|caldav)\b", prompt)
                )
                pull_res = _mod("cal_sync").maybe_auto_pull(BRAIN, urgent=is_cal_urgent, timeout=2.0)
                if pull_res:
                    bits = []
                    if pull_res.get("pulled_new"):
                        bits.append(f"+{pull_res['pulled_new']} new")
                    if pull_res.get("pulled_updated"):
                        bits.append(f"~{pull_res['pulled_updated']} updated")
                    if pull_res.get("pulled_cancelled"):
                        bits.append(f"-{pull_res['pulled_cancelled']} cancelled")
                    if pull_res.get("open_conflicts"):
                        bits.append(f"{pull_res['open_conflicts']} open conflict(s) (`{py} -I {tools_py} cal conflicts`)")
                    if pull_res.get("auth_warnings"):
                        bits.append(f"auth renew needed: {', '.join(pull_res['auth_warnings'])}")
                    if bits:
                        lines.append(f"Atlas cal-sync -> {', '.join(bits)}.")
            except Exception as exc:
                _log_hook_error("prompt.cal_sync", exc)
        ext_hits = _detect_user_extensions(prompt)[:2]
        if ext_hits and sess.get("coach_mode") and not c_mode:
            clear_coach_mode = True
            new_coach_idle = None
        for ext_name, ext_rel, ext_cmd in ext_hits:
            cli_bit = f"; CLI: `{py} -I {tools_py} {ext_cmd} ...`" if ext_cmd else ""
            lines.append(f"Atlas user extension -> skill '{ext_name}' ({_show(ext_rel, cwd)}){cli_bit}.")

    # 4. Capture-first signals (explicit "remember", corrections, and substantive new facts/dates/amounts)
    if not do_not_store:
        if SIGNAL_EXPLICIT.search(prompt):
            kind = "explicit"
        elif SIGNAL_CORRECTION.search(prompt):
            kind = "correction"
        elif not in_project and SIGNAL_FACT.search(prompt) and not SIGNAL_META_SKIP.search(prompt):
            kind = "fact"
        else:
            kind = ""
        if kind:
            new_signal = kind
            lines.append(f"Atlas learning signal ({kind}): {LEARN_HINTS[kind]}.")

    # 5. Surgical named-entity / alias / ID / domain-tag leads (zero speculative full-text noise; skipped inside code projects)
    if not in_project:
        skip = {p["page"] for p, _ in routes}
        plain = re.sub(r"[A-Za-z]:[\\/][^\s\"'`]*|~?/[\w.-]+/[^\s\"'`]*", " ", prompt)
        if len(plain.strip()) >= 3:
            found, _linked = ge.compute_prompt_hints(
                BRAIN, plain, idx, tag_vocab(), _vocab(idx, skip), skip,
                max_hints=MAX_HINTS, max_df_share=MAX_DF_SHARE, db_path=CACHE,
            )
        else:
            found = []
        if found:
            lines.append(f"Atlas entity leads (read matched leads directly; run `{py} -I {tools_py} find <words>` only if a lead is missing):")
            for rel, summary, terms in found:
                lines.append(f"- {_show(rel, cwd)}" + (f" — {summary}" if summary else "") + f" [{', '.join(terms)}]")

    if not PROBE:
        def _mut_prompt(cur):
            cs = _session(cur, session)
            if do_not_store:
                cs["do_not_store"] = True
                cs.pop("signal", None)
            else:
                cs.pop("do_not_store", None)
            if clear_project:
                cs.pop("project", None)
            if new_routed:
                existing_r = cs.setdefault("routed", [])
                for slug in new_routed:
                    if slug not in existing_r:
                        existing_r.append(slug)
                cs["project"] = new_project
            if clear_coach_mode:
                cs.pop("coach_mode", None)
                cs.pop("coach_turns_idle", None)
            elif new_coach_mode:
                cs["coach_mode"] = new_coach_mode
                cs["coach_turns_idle"] = 0
            elif new_coach_idle is not None:
                cs["coach_turns_idle"] = new_coach_idle
            if new_signal:
                cs["signal"] = new_signal
            if err_notified:
                cur["last_error_notified"] = err_notified
            if err_mtime_seen > float(cur.get("last_error_log_mtime") or 0.0):
                cur["last_error_log_mtime"] = err_mtime_seen
        update_state(_mut_prompt)
    return "\n".join(lines)


# ---------------------------------------------------------------- stop

def autocommit_and_push():
    if not os.path.isdir(os.path.join(BRAIN, ".git")):
        return
    if _git("status", "--porcelain").stdout.strip():
        _git("add", "-A")
        _git("commit", "-q", "-m", "atlas: auto-commit at end of turn")
    if not _git("remote").stdout.strip():
        return
    st = _state()
    # Push after every turn with new commits (other devices should see them soon); only after a failed push (offline)
    # wait PUSH_RETRY_MIN before trying again, so turns do not keep stalling on a dead network.
    failed = _age_days(st["push_failed"]) if st.get("push_failed") else None
    if failed is not None and failed * 1440 < PUSH_RETRY_MIN:
        return
    ahead = _git("rev-list", "--count", "@{u}..HEAD")
    if ahead.returncode == 0 and ahead.stdout.strip() == "0":
        return
    branch = _git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or "main"
    ok = _git("push", "-q", "-u", "origin", branch, timeout=12).returncode == 0
    def _mut_push(cur):
        if ok:
            cur["last_push"] = _now_iso()
            cur.pop("push_failed", None)
        else:
            cur["push_failed"] = _now_iso()
    update_state(_mut_push)


def _autolink_daily_entry(line_text, journal_dir):
    """Turn recognized existing `brain/` paths in a daily-log line into relative Markdown links."""
    masked = re.sub(r"!?\[[^\]]*\]\([^)]*\)", lambda m: " " * len(m.group(0)), line_text)
    out = line_text
    for m in reversed(list(_mod("graph_engine").BRAIN_PATH_RX.finditer(masked))):
        raw_p = m.group(2)
        rel = raw_p[6:] if raw_p.startswith("brain/") else raw_p
        full = os.path.join(BRAIN, rel)
        if os.path.isfile(full):
            href = os.path.relpath(full, journal_dir).replace("\\", "/")
            out = out[:m.start()] + f"[{raw_p}]({href})" + out[m.end():]
    return out


_NOTHING_NEW_RX = re.compile(r"^(?:nothing\s+new|nichts\s+neues)(?:\s*\([^)]*\))?\.?$", re.I)


def daily_log(text, context):
    """Append the `Atlas:` line(s) to journal/<year>/<date>.md (0 tokens: the script writes it)."""
    # Antigravity transcripts are JSON: cut the line where the JSON string ends ("}, ", ...).
    found = [re.split(r'(?<!\\)"\s*[,}\]]', m.group(1))[0].strip().strip('"\\')
             for m in MARKER_LINE.finditer(text or "")]
    found = [f for f in found if f and not f.lower().startswith("reminder") and not _NOTHING_NEW_RX.match(f)]
    if not found:
        return
    today = dt.date.today().isoformat()
    path = os.path.join(BRAIN, "journal", today[:4], f"{today}.md")
    jdir = os.path.dirname(path)
    os.makedirs(jdir, exist_ok=True)
    try:
        with open(path, encoding="utf-8") as fh:
            current = fh.read()
    except OSError:
        current = (f"---\nsummary: Daily log {today} (written by the stop hook from `Atlas:` lines)\n"
                   f"tags: [log]\n---\n# {today} · Log\n\n")
    stamp = dt.datetime.now().strftime("%H:%M")
    new = []
    for f in found:
        raw_cut = f[:300]
        linked = _autolink_daily_entry(raw_cut, jdir)
        if raw_cut not in current and linked not in current:
            new.append(f"- {stamp} · {context} · {linked}")
    if new:
        body = current.rstrip("\n")
        payload = body + ("\n\n" if body.endswith("· Log") else "\n") + "\n".join(new) + "\n"
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
        os.replace(tmp, path)


IGNORED_TOOLS = re.compile(r"(?i)todo|plan|wrap_up|toolsearch|askuserquestion|read_widget|mark_chapter")
AG_WORK = re.compile(r"(?i)run_command|write_to_file|replace_file_content|multi_replace|edit_file|create_file|"
                     r"view_file|read_url|search_web|\"tool_?(?:name|call)s?\"")
REMINDER = ("Atlas reminder - work was done without an `Atlas:` line. If something lasting came up (a decision, a "
            "gotcha, how to build or test, a fact about the user's life), file it where it belongs now; then end "
            "with one line `Atlas: <what changed where>` or `Atlas: nothing new`. Do not repeat the rest of the answer.")
REMINDER_SIGNAL = ("Atlas reminder - the user gave a learning signal ({kind}) this turn and nothing was filed. Keep it "
                   "now (correction: fix the page and record the lesson in howto/; 'from now on': a rule in howto/ or "
                   "brain/settings.md), then end with one line `Atlas: <what changed where>`. Do not repeat the answer.")
LEARN_SUGGEST = (" This chat has run {n} turns without filing anything: suggest /atlas-learn to the user once.")


def _claude_turn_did_work(transcript_path):
    rows = []
    with open(transcript_path, encoding="utf-8") as fh:
        for line in fh:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    ids = [r.get("promptId") for r in rows if r.get("type") == "user" and r.get("promptId")]
    start = 0
    if ids:
        start = next(i for i, r in enumerate(rows) if r.get("type") == "user" and r.get("promptId") == ids[-1])
    for r in rows[start:]:
        if r.get("type") != "assistant" or r.get("isSidechain"):
            continue
        content = (r.get("message") or {}).get("content")
        for b in content if isinstance(content, list) else []:
            if b.get("type") == "tool_use" and not IGNORED_TOOLS.search(b.get("name") or ""):
                return True
    return False


def _decide(session, marker_seen, did_work, dry_run=False):
    """Reminder text or None. Settings `reminder`: signals (default) | every-turn | rare."""
    s = settings()
    result = [None]

    def _apply(st):
        sess = _session(st, session)
        sess["turns"] = sess.get("turns", 0) + 1
        if sess.pop("do_not_store", False):
            sess.pop("signal", None)
            result[0] = None
            return
        signal = sess.pop("signal", "")
        if marker_seen:
            sess["last_marker"], sess["since_marker"] = _now_iso(), 0
            result[0] = None
            return
        sess["since_marker"] = sess.get("since_marker", 0) + 1
        mode = s.get("reminder", "signals")
        reason = None
        if signal in ("explicit", "correction") and mode in ("signals", "every-turn", "rare"):
            reason = REMINDER_SIGNAL.format(kind=signal)
        elif signal == "fact" and mode in ("signals", "every-turn"):
            reason = REMINDER_SIGNAL.format(kind="new fact/date/amount")
        elif did_work and mode == "every-turn":
            reason = REMINDER
        elif did_work and mode == "signals":
            last = max(sess.get("last_marker", ""), sess.get("last_nag", ""))
            if not last or (_age_days(last) or 0) * 1440 >= NAG_MINUTES:
                reason = REMINDER
        if reason and sess.get("since_marker", 0) >= LEARN_SUGGEST_TURNS and not sess.get("learn_suggested"):
            sess["learn_suggested"] = True
            reason += LEARN_SUGGEST.format(n=sess["since_marker"])
        if reason:
            sess["last_nag"] = _now_iso()
        result[0] = reason

    if dry_run or PROBE:
        _apply(_state())
    else:
        update_state(_apply)
    return result[0]


def _auto_heal_dirty_brain_pages():
    """Run zero-token auto-integrity (`[[wikilinks]]`, tag synonyms, `related:` edges, SQLite sync) on dirty `.md` pages."""
    dirty = []
    if os.path.isdir(os.path.join(BRAIN, ".git")):
        res = _git("status", "--porcelain", "-uall")
        if res.returncode == 0 and res.stdout.strip():
            for raw_ln in res.stdout.splitlines():
                if len(raw_ln) < 4 or "D" in raw_ln[:2]:
                    continue
                p_part = raw_ln[3:].strip()
                if " -> " in p_part:
                    p_part = p_part.split(" -> ", 1)[1].strip()
                p_part = p_part.strip('"')
                if p_part.lower().endswith(".md") and not p_part.startswith(("_atlas/", "_secrets/", "_archive/")):
                    dirty.append(p_part)
    else:
        st = _state()
        cutoff = float(st.get("last_autoheal_ts") or (time.time() - 300.0))
        for dp, dns, fns in os.walk(BRAIN):
            dns[:] = [d for d in dns if not d.startswith((".", "_atlas", "_secrets", "_archive"))]
            for fn in fns:
                if not fn.lower().endswith(".md"):
                    continue
                full = os.path.join(dp, fn)
                try:
                    if os.path.getmtime(full) >= cutoff:
                        dirty.append(os.path.relpath(full, BRAIN).replace("\\", "/"))
                except OSError:
                    continue
        now_ts = time.time()
        update_state(lambda cur: cur.__setitem__("last_autoheal_ts", now_ts))
    return _mod("graph_engine").auto_heal_dirty_pages(BRAIN, dirty, tag_vocab_map=tag_vocab(), db_path=CACHE)


READONLY_AG_TOOLS = {
    "read_file", "view_file", "view_file_outline", "view_code_item", "grep_search", "find_by_name",
    "list_dir", "list_resources", "read_resource", "read_url", "read_url_content", "search_web",
    "ask_question", "list_plugin_accounts", "search_marketplace", "manage_task", "manage_subagents",
    "update_focus", "update_steps", "read_board", "swarm_wait",
}
_BENIGN_REDIRECT_RX = re.compile(
    r"(?i)(?:\b\d+>&\d+|\b[12]>\s*(?:/dev/null|\$null|NUL)\b)"
)
_MUTATING_SHELL_RX = re.compile(
    r"(?i)(?:(?<!-)--(?:execute|fix)\b|\btodo\s+(?:done|move|unschedule|skip|reopen|add)\b|"
    r"\bcal\s+(?:create|update|delete|rsvp|sync|push|auth|resolve|init)\b|"
    r"\bcoach\s+(?:note|sync|zwo|auth-strava)\b|\bstate\s+--set\b|"
    r"\bmail\s+(?:init|ingest|move|copy|trash|delete|flags|labels|mkdir)\b|"
    r"\bgit(?:\.exe)?\s+(?:commit|push|add|tag|checkout|switch|merge|rebase|reset|stash|clean|rm|mv)\b|"
    r"\bfind\b[^\n]*\s-(?:delete|exec|execdir|ok|okdir)\b|"
    r"\b(?:rm|mv|cp|mkdir|rmdir|touch|chmod|chown|ln|tee|install|dd|truncate|"
    r"del|erase|ren|copy|move|icacls|attrib|"
    r"Set-Content|Add-Content|Out-File|Remove-Item|Move-Item|Copy-Item|New-Item|Rename-Item|Clear-Content)\b|"
    r"\bsed\s+-i\b|\b(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?\s+(?:-[A-Za-z0-9.]+\s+)*-c\b)"
)
_READONLY_CMD_HEAD_RX = re.compile(
    r"(?i)^(?:ls|dir|cat|head|tail|more|grep|egrep|fgrep|rg|find|findstr|wc|stat|file|pwd|whoami|id|uname|date|echo|ps|"
    r"which|where(?:\.exe)?|type|true|diff|sort|uniq|cut|tr|"
    r"Get-ChildItem|Get-Content|Get-Item|Get-ItemProperty|Get-Location|Select-String|Test-Path|"
    r"Where-Object|Select-Object|Measure-Object|Sort-Object|Format-Table|Format-List|Out-String|Write-Output|"
    r"git(?:\.exe)?\s+(?:-C\s+(?:\"[^\"]+\"|'[^']+'|\S+)\s+)?(?:status|log|diff|show|branch|rev-parse|ls-remote|remote)|"
    r"(?:[\"']?(?:[A-Za-z]:[\\/][^\"']+?|/[^\"'\s]+?)[\\/])?(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?[\"']?"
    r"(?:\s+-\d+(?:\.\d+)?)?(?:\s+-[IBu]+)*\s+(?:[\"'][^\"']*atlas(?:_mail)?\.py[\"']|\S*atlas(?:_mail)?\.py))(?=$|\s)"
)


def _split_shell_segments(cmd):
    """Quote-aware splitter on unquoted `&&`, `||`, `;`, `|`.

    Returns None (fail-closed -> treated as mutating) on any unquoted `>` / `&`,
    process substitution (`<(` / `>(`), unterminated quote, or command substitution
    (`$(` or backtick, both unquoted and inside double quotes).
    """
    segs, buf = [], []
    quote = None
    i, n = 0, len(cmd)
    while i < n:
        ch = cmd[i]
        nxt = cmd[i + 1] if i + 1 < n else ""
        if quote == "'":
            if ch == "'":
                quote = None
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(nxt)
            i += 2
            continue
        if quote == '"':
            if ch == "`" or (ch == "$" and nxt == "("):
                return None
            if ch == '"':
                quote = None
            buf.append(ch)
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "`" or (ch in ("$", "<", ">") and nxt == "(") or ch == ">":
            return None
        if (ch == "&" and nxt == "&") or (ch == "|" and nxt == "|"):
            seg = "".join(buf).strip()
            if seg:
                segs.append(seg)
            buf = []
            i += 2
            continue
        if ch == "&":
            return None
        if ch in (";", "|"):
            seg = "".join(buf).strip()
            if seg:
                segs.append(seg)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if quote is not None:
        return None
    seg = "".join(buf).strip()
    if seg:
        segs.append(seg)
    return segs


def _is_readonly_shell_cmd(cmd_raw):
    cmd = _BENIGN_REDIRECT_RX.sub(" ", str(cmd_raw or "")).strip()
    if not cmd:
        return True
    if _MUTATING_SHELL_RX.search(cmd):
        return False
    parts = _split_shell_segments(cmd)
    if parts is None:
        return False
    if not parts:
        return True
    for seg in parts:
        seg_clean = seg.strip()
        if not seg_clean:
            continue
        if not _READONLY_CMD_HEAD_RX.match(seg_clean):
            return False
    return True


def _parse_antigravity_turn(transcript_path):
    """Parse Antigravity `transcript.jsonl` from the last `USER_INPUT` onward.

    Returns `(assistant_content_only, did_mutating_work)` so model `thinking` and tool outputs
    never leak into `daily_log`, and pure read-only lookups (`read_file`, `ls`, `atlas.py find`)
    never trigger false `Stop hook blocked termination` nudges.
    """
    if not transcript_path or not os.path.isfile(transcript_path):
        return "", False
    try:
        size = os.path.getsize(transcript_path)
        offset = max(0, size - 600_000)
        with open(transcript_path, "rb") as fh:
            fh.seek(offset)
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return "", False

    raw_lines = tail.splitlines()
    if offset > 0 and raw_lines:
        raw_lines = raw_lines[1:]

    rows = []
    for ln in raw_lines:
        ln_s = ln.strip()
        if not ln_s:
            continue
        try:
            obj = json.loads(ln_s)
            if isinstance(obj, dict):
                rows.append(obj)
        except ValueError:
            continue

    if not rows:
        return "", bool(AG_WORK.search(tail[-60_000:]))

    last_user_idx = -1
    for i, r in enumerate(rows):
        if r.get("type") == "USER_INPUT":
            last_user_idx = i
    turn_rows = rows[last_user_idx + 1:] if last_user_idx >= 0 else rows

    contents = []
    did_work = False
    for r in turn_rows:
        if r.get("type") != "PLANNER_RESPONSE":
            continue
        c = r.get("content")
        if isinstance(c, str) and c.strip():
            contents.append(c)
        for tc in (r.get("tool_calls") or []):
            if not isinstance(tc, dict):
                continue
            tname = str(tc.get("name") or "").strip()
            tlow = tname.lower()
            if not tlow or IGNORED_TOOLS.search(tlow) or tlow in READONLY_AG_TOOLS:
                continue
            if tlow == "run_command":
                args_obj = tc.get("args") or {}
                raw_cmd = args_obj.get("CommandLine", "") if isinstance(args_obj, dict) else ""
                if isinstance(raw_cmd, str) and raw_cmd.startswith('"') and raw_cmd.endswith('"'):
                    try:
                        raw_cmd = json.loads(raw_cmd)
                    except ValueError:
                        pass
                if _is_readonly_shell_cmd(raw_cmd):
                    continue
            did_work = True

    return "\n\n".join(contents), did_work


def _detect_deleted_open_calendar_tasks():
    """Return open non-workout tasks present in `HEAD:calendar/*.md` that vanished completely from disk.

    Covers `calendar/README.md` and all extra `calendar/*.md` layer files whose frontmatter
    `cal_mode` is not `read-only`. Marking a task `[x]` or `[-]`, rescheduling its date/time,
    promoting an undated task into `## Timeline`, or slightly rewording it are all recognized
    as preserved (zero false positives).
    """
    if not os.path.isdir(os.path.join(BRAIN, ".git")):
        return []
    st_res = _git("status", "--porcelain", "--", "calendar")
    if st_res.returncode != 0 or not (st_res.stdout or "").strip():
        return []
    dirty_rels = []
    for raw_ln in st_res.stdout.splitlines():
        if len(raw_ln) < 4:
            continue
        p_part = raw_ln[3:].strip()
        if " -> " in p_part:
            p_part = p_part.split(" -> ", 1)[1].strip()
        p_part = p_part.strip('"')
        if p_part.startswith("calendar/") and p_part.lower().endswith(".md") and p_part not in dirty_rels:
            dirty_rels.append(p_part)
    if not dirty_rels:
        return []

    deleted = []
    for rel in dirty_rels:
        head_res = _git("show", f"HEAD:{rel}")
        if head_res.returncode != 0 or not head_res.stdout:
            continue
        head_fm = frontmatter(head_res.stdout)
        if str(head_fm.get("cal_mode") or "").strip().lower() == "read-only":
            continue
        head_lines = head_res.stdout.splitlines()
        cal_path = os.path.join(BRAIN, rel)
        if os.path.isfile(cal_path):
            try:
                with open(cal_path, encoding="utf-8", errors="replace") as fh:
                    cur_text = fh.read()
            except OSError:
                continue
            cur_fm = frontmatter(cur_text)
            if str(cur_fm.get("cal_mode") or "").strip().lower() == "read-only":
                continue
            cur_lines = cur_text.splitlines()
        else:
            cur_lines = []

        cur_all = []
        cur_sync_ids = set()
        ce = _mod("cal_engine")
        cs = _mod("cal_sync")
        for _idx, _box, rest in ce.find_checkbox_lines(cur_lines):
            clean_r, cur_uid = cs.strip_sync_comment(rest)
            if cur_uid:
                cur_sync_ids.add(cur_uid)
            n = ce._norm_todo_compare(clean_r)
            if n:
                cur_all.append((n, _cal_tokens(n)))

        for _idx, box, rest in ce.find_checkbox_lines(head_lines):
            if box != " ":
                continue
            if "[workout" in rest.lower():
                continue
            head_clean, head_uid = cs.strip_sync_comment(rest)
            if head_uid and head_uid in cur_sync_ids:
                continue
            old_norm = ce._norm_todo_compare(head_clean)
            if len(old_norm) < 3:
                continue
            old_toks = _cal_tokens(old_norm)
            found = False
            for c_norm, c_toks in cur_all:
                if old_norm == c_norm or old_norm in c_norm or c_norm in old_norm:
                    found = True
                    break
                if old_toks and c_toks:
                    ov = len(old_toks & c_toks)
                    if ov >= 2 and ov / max(min(len(old_toks), len(c_toks)), 1) >= 0.6:
                        found = True
                        break
            if not found:
                label = head_clean.strip()[:120]
                if rel != "calendar/README.md":
                    label = f"{label} ({rel})"
                deleted.append(label)
    return deleted


def stop(agent, data):
    if PROBE:
        # Read-only dry-run under `ATLAS_PROBE=1`: exercises payload parsing, transcript parsing,
        # calendar safety guard, and decision logic with zero disk/git/remote mutations.
        _ = _state()
        _ = settings()
        if agent == "claude":
            session = str(data.get("session_id") or "")
            last = data.get("last_assistant_message") or ""
            tp = data.get("transcript_path")
            did_work = bool(tp and os.path.isfile(tp) and _claude_turn_did_work(tp))
        else:
            session = str(data.get("conversationId") or "")
            last, did_work = _parse_antigravity_turn(data.get("transcriptPath"))
        _ = _detect_deleted_open_calendar_tasks()
        _ = _decide(session, bool(MARKER.search(last)), did_work, dry_run=True)
        return
    st = _state()
    s = settings()
    ag_did_work = False
    if agent == "claude":
        session = str(data.get("session_id") or "")
        last = data.get("last_assistant_message") or ""
    else:
        session = str(data.get("conversationId") or "")
        last, ag_did_work = _parse_antigravity_turn(data.get("transcriptPath"))
    context = st.get("sessions", {}).get(session, {}).get("project") or "—"
    if s.get("daily_log", "on") != "off" and not st.get("sessions", {}).get(session, {}).get("do_not_store"):
        try:
            daily_log(last, context)
        except Exception as exc:
            _log_hook_error("stop.daily_log", exc)
    try:
        _auto_heal_dirty_brain_pages()
    except Exception as exc:
        _log_hook_error("stop.auto_heal", exc)
    deleted_cal_tasks = []
    try:
        deleted_cal_tasks = _detect_deleted_open_calendar_tasks()
    except Exception as exc:
        _log_hook_error("stop.calendar_guard", exc)
    if not deleted_cal_tasks:
        try:
            _mod("cal_sync").auto_push_on_stop(BRAIN, timeout=4.0)
        except Exception as exc:
            _log_hook_error("stop.cal_sync_push", exc)
        try:
            autocommit_and_push()
        except Exception as exc:
            _log_hook_error("stop.autocommit", exc)
    guard_reason = None
    if deleted_cal_tasks:
        preview = "; ".join(deleted_cal_tasks[:4])
        if len(deleted_cal_tasks) > 4:
            preview += f" (+{len(deleted_cal_tasks) - 4} more)"
        guard_reason = (
            f"Atlas safety guard - {len(deleted_cal_tasks)} open task(s) were deleted from calendar/ "
            f"instead of marked [x] or [-]: {preview}. Auto-commit and external calendar push were skipped "
            f"to protect these tasks. Restore any accidentally removed task(s) from git "
            f"(`git -C brain checkout -- calendar/` or `git -C brain show HEAD:calendar/README.md`) "
            f"or confirm intentional deletion with the user."
        )
    marker = bool(MARKER.search(last))
    if agent == "claude":
        if data.get("stop_hook_active"):
            return
        if guard_reason:
            emit_continue(agent, guard_reason)
            return
        tp = data.get("transcript_path")
        did_work = bool(tp and os.path.isfile(tp) and _claude_turn_did_work(tp))
        reason = _decide(session, marker, did_work)
        if reason:
            emit_continue(agent, reason)
        return
    if data.get("continuationActive") or data.get("fullyIdle") is False:
        return
    if data.get("terminationReason") not in (None, "model_stop", "NO_TOOL_CALL"):
        return
    # Extra state guard in case older Antigravity builds omit `continuationActive`.
    key = hashlib.sha256((session + (data.get("lastUserInput") or "")).encode("utf-8")).hexdigest()[:16]
    if guard_reason:
        g_key = f"guard:{key}"
        if _state().get("antigravity_last_guard") != g_key:
            update_state(lambda cur: cur.__setitem__("antigravity_last_guard", g_key))
            emit_continue(agent, guard_reason)
        return
    if _state().get("antigravity_last_nudge") == key:
        return
    reason = _decide(session, marker, ag_did_work)
    if reason:
        update_state(lambda cur: cur.__setitem__("antigravity_last_nudge", key))
        emit_continue(agent, reason)


# ---------------------------------------------------------------- main

def main():
    agent = sys.argv[1] if len(sys.argv) > 1 else ""
    event = sys.argv[2] if len(sys.argv) > 2 else ""
    if agent not in ("claude", "antigravity") or event not in ("session", "prompt", "stop"):
        return
    if _PRE_PARSED_DATA is not None:
        data = _PRE_PARSED_DATA
    else:
        if _PRE_RAW_STDIN is not None:
            raw = _PRE_RAW_STDIN
        elif sys.stdin.isatty():
            raw = ""
        else:
            buf = getattr(sys.stdin, "buffer", None)
            raw = buf.read().decode("utf-8", errors="replace") if buf is not None else sys.stdin.read()
        data = json.loads(raw or "{}")
    if agent == "antigravity":
        paths = data.get("workspacePaths") or []
        cwd, session = (paths[0] if paths else os.getcwd()), str(data.get("conversationId") or "")
    else:
        cwd, session = data.get("cwd") or os.getcwd(), str(data.get("session_id") or "")
    if event == "session":
        if agent == "antigravity" and not PROBE:
            session_warmup(cwd, session)
            return
        emit_context(agent, event, session_text(cwd, session))
    elif event == "prompt":
        if agent == "antigravity":
            if int(data.get("invocationNum") or 0) != 0:
                return
            prompt = data.get("lastUserInput") or ""
        else:
            prompt = data.get("prompt") or ""
        if AUTOMATED.search(prompt):
            return
        if agent == "antigravity":
            today = dt.date.today().isoformat()
            st_pre = _state()
            sess_pre = st_pre.get("sessions", {}).get(session, {}) if session else {}
            need_session = PROBE or (not session) or (sess_pre.get("session_injected") != today)
            s_out = ""
            if need_session:
                # `SessionStart` (`session_warmup`) owns git pull in Antigravity so `PreInvocation` stays <300 ms
                # and never collides with a concurrent `SessionStart` on `.git/index.lock`.
                s_out = session_text(cwd, session, skip_pull=True)
            p_out = prompt_text(prompt, cwd, session)
            emit_context(agent, event, "\n".join(x for x in (s_out, p_out) if x), persistent=need_session)
            return
        emit_context(agent, event, prompt_text(prompt, cwd, session))
    else:
        stop(agent, data)


if __name__ == "__main__":
    _PROBE_ERRORS.clear()
    try:
        main()
    except Exception as exc:
        _log_hook_error("main", exc)
        if PROBE:
            sys.exit(1)
    if PROBE and _PROBE_ERRORS:
        sys.exit(1)
    sys.exit(0)
