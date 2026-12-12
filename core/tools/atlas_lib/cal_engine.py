"""Atlas Calendar & To-Do Markdown Engine + Headless Loopback OAuth Callback Server (Python 3 stdlib only).

Handles atomic, lock-serialized Markdown task mutations inside `<BRAIN>/` (`toggle`, `reschedule`,
`unschedule`, `add`, opt-in `rollover_today`), zero-token free-day suggestions for smart overdue
triage, and a minimal headless `127.0.0.1` OAuth loopback callback server (`atlas-oauth-v8`) for
1-click connectors (Google Calendar, Strava, Hammerhead Karoo, Google Health).
"""
import contextlib
import datetime as dt
import errno
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request

sys.dont_write_bytecode = True

OAUTH_SERVER_HEALTH_TOKEN = b"atlas-oauth-v8"
# Backward-compatible alias for tests/scripts importing the token name
CAL_SERVER_HEALTH_TOKEN = OAUTH_SERVER_HEALTH_TOKEN

_THREAD_WRITE_LOCK = threading.RLock()
_THREAD_WRITE_LOCK_STATE = threading.local()
_CHECKBOX_LINE_RX = re.compile(r"^(\s*(?:[-*+]|\d+\.)?\s*)\[([ xX-])\](\s+.*)$")
_FENCE_RX = re.compile(r"^\s*(`{3,}|~{3,})")
_SYNC_MARKER_RX = re.compile(r"\s*<!--\s*g:[A-Za-z0-9_-]{4,24}\s*-->\s*")
_ORIG_DATE_RX = re.compile(r"\((?:orig|seit)\s+(\d{4}-\d{2}-\d{2})\)", re.I)

# Canonical Markdown timeline parser regexes & aliases (Single Source of Truth for cal_sync & hooks)
SYNC_ID_RX = re.compile(r"\s*<!--\s*g:([A-Za-z0-9_-]{4,24})\s*-->\s*")
LOCAL_FLAG_RX = re.compile(r"(?:^|\s)#local(?=\s|$)", re.I)
FORCE_SYNC_FLAG_RX = re.compile(r"(?:^|\s)#sync(?=\s|$)", re.I)
LAYER_TAG_RX = re.compile(r"(?:^|\s)@([a-zA-Z0-9_-]{2,24})(?=\s|$)")
DATE_LINE_RX = re.compile(
    r"^\s*(?:[-*+]|\d+\.)?\s*(?:(\[[ xX-]\])\s+)?(?:yearly\s+)?"
    r"(\d{4}-\d{2}-\d{2}|--?\d{2}-\d{2}|\d{2}-\d{2})(?:\.\.(\d{4}-\d{2}-\d{2}))?\s+(.+?)\s*$",
    re.I,
)
TIME_PREFIX_RX = re.compile(r"^(\d{1,2}:\d{2}(?:-\d{1,2}:\d{2})?)\s+(.+)$")
KIND_PREFIX_RX = re.compile(r"^\[([a-zA-Z_-]+)(?::([a-zA-Z0-9_-]+))?\]\s*(.+)$")

KIND_ALIASES = {
    "workout": ("workout", ""), "training": ("workout", ""),
    "cycling": ("workout", "cycling"), "ride": ("workout", "cycling"),
    "rad": ("workout", "cycling"), "rennrad": ("workout", "cycling"),
    "running": ("workout", "running"), "run": ("workout", "running"), "lauf": ("workout", "running"),
    "strength": ("workout", "strength"), "kraft": ("workout", "strength"),
    "gym": ("workout", "strength"), "swim": ("workout", "swim"),
    "goal": ("goal", ""), "race": ("goal", "A"), "wettkampf": ("goal", "A"), "ziel": ("goal", ""),
    "blocked": ("blocked", ""), "blocker": ("blocked", ""), "urlaub": ("blocked", "vacation"),
    "vacation": ("blocked", "vacation"), "reise": ("blocked", "travel"), "trip": ("blocked", "travel"),
    "busy": ("blocked", ""), "abwesend": ("blocked", ""),
    "birthday": ("birthday", ""), "geburtstag": ("birthday", ""), "bday": ("birthday", ""),
    "anniversary": ("birthday", "anniversary"), "jahrestag": ("birthday", "anniversary"),
    "todo": ("todo", ""), "task": ("todo", ""), "aufgabe": ("todo", ""),
    "deadline": ("deadline", ""), "frist": ("deadline", ""),
    "event": ("event", ""), "termin": ("event", ""), "meeting": ("event", ""),
}

_WEEKDAY_ALIASES = {
    "montag": 0, "mo": 0, "mon": 0, "monday": 0,
    "dienstag": 1, "di": 1, "tue": 1, "tues": 1, "tuesday": 1,
    "mittwoch": 2, "mi": 2, "wed": 2, "wednesday": 2,
    "donnerstag": 3, "do": 3, "thu": 3, "thur": 3, "thurs": 3, "thursday": 3,
    "freitag": 4, "fr": 4, "fri": 4, "friday": 4,
    "samstag": 5, "sa": 5, "sat": 5, "saturday": 5, "sonnabend": 5,
    "sonntag": 6, "so": 6, "sun": 6, "sunday": 6,
}


def strip_sync_comment(text):
    """Strip all `<!-- g:<uid> -->` comments anywhere in line; returns `(clean_text, first_uid_or_empty)`."""
    s = str(text or "")
    matches = list(SYNC_ID_RX.finditer(s))
    if not matches:
        return s, ""
    uid = matches[0].group(1)
    lead_len = len(s) - len(s.lstrip(" \t"))
    lead = s[:lead_len]
    body = SYNC_ID_RX.sub(" ", s[lead_len:])
    body = re.sub(r"[ \t]{2,}", " ", body).strip()
    return (f"{lead}{body}" if body else lead.rstrip()), uid


def _next_yearly_date(month, day, today):
    """Return the next occurrence of `(month, day)` on or after `today` (clamping Feb 29 on non-leap years)."""
    for yr in (today.year, today.year + 1):
        eff_day = day
        if month == 2 and day == 29:
            try:
                cand = dt.date(yr, 2, 29)
            except ValueError:
                cand = dt.date(yr, 2, 28)
        else:
            cand = dt.date(yr, month, eff_day)
        if cand >= today:
            return cand
    return dt.date(today.year + 1, month, min(day, 28))


def parse_timeline_line(raw, rel="", line_no=0, today=None, default_kind="event", expand_yearly=False):
    """Canonical parser for dated Atlas timeline & `due:` lines (shared by `cal_sync`, `cal_engine` & hooks).

    Handles checkboxes (`[ ]`/`[x]`/`[-]`), non-trailing/duplicate `<!-- g:uid -->`, date ranges,
    `HH:MM`/`HH:MM-HH:MM`, `[kind:subkind]` aliases, `[birthday]`/`jahrestag`/`hochzeitstag`,
    `#local`, `#sync`, `@layer`, and optional yearly `--MM-DD` / birthday projection.
    """
    today = today or dt.date.today()
    no_id, sync_id = strip_sync_comment(raw)
    m = DATE_LINE_RX.match(no_id)
    if not m:
        return None
    box = (m.group(1) or "").strip().lower()
    status = "done" if box == "[x]" else ("skipped" if box == "[-]" else "open")
    d1_str, d2_str, rest = m.group(2), m.group(3), m.group(4).strip()

    time_str = ""
    tm = TIME_PREFIX_RX.match(rest)
    if tm:
        time_str, rest = tm.group(1), tm.group(2).strip()

    kind, subkind = (default_kind or "event"), ""
    km = KIND_PREFIX_RX.match(rest)
    if km:
        rk = km.group(1).lower()
        rs = (km.group(2) or "").strip()
        mk, ms = KIND_ALIASES.get(rk, (rk, ""))
        kind, subkind = mk, rs or ms
        rest = km.group(3).strip()
    elif re.search(r"\b(geburtstag|birthday)\b", rest, re.I):
        kind = "birthday"
    elif re.search(r"\b(jahrestag|anniversary|hochzeitstag)\b", rest, re.I):
        kind, subkind = "birthday", "anniversary"
    elif d2_str and re.search(r"\b(urlaub|dienstreise|trainingslager|reise|blocked|vacation)\b", rest, re.I):
        kind = "blocked"

    is_local = bool(LOCAL_FLAG_RX.search(rest))
    force_sync = bool(FORCE_SYNC_FLAG_RX.search(rest))
    m_layer = LAYER_TAG_RX.search(rest)
    layer_override = m_layer.group(1).lower() if m_layer else ""

    clean_what = LOCAL_FLAG_RX.sub(" ", rest)
    clean_what = FORCE_SYNC_FLAG_RX.sub(" ", clean_what)
    clean_what = re.sub(r"\s+", " ", clean_what).strip()

    explicit_yearly = (
        bool(re.match(r"^\s*(?:[-*+]|\d+\.)?\s*(?:\[[ xX-]\]\s+)?(?:yearly\s+|--)", no_id, re.I))
        or len(d1_str) < 10
    )
    yearly = explicit_yearly or kind == "birthday"

    if len(d1_str) < 10:
        if not expand_yearly:
            return None
        mm_dd = d1_str.lstrip("-")
        try:
            mm, dd = map(int, mm_dd.split("-"))
            start_d = end_d = _next_yearly_date(mm, dd, today)
        except ValueError:
            return None
    else:
        try:
            start_d = dt.date.fromisoformat(d1_str)
            is_instance_date = (
                not explicit_yearly
                and (bool(sync_id) or (str(rel).startswith("calendar/") and start_d.year >= today.year - 1))
            )
            if expand_yearly and yearly and not d2_str and not is_instance_date:
                birth_year = start_d.year
                start_d = end_d = _next_yearly_date(start_d.month, start_d.day, today)
                if birth_year < start_d.year and f"{start_d.year - birth_year}" not in clean_what:
                    clean_what = f"{clean_what} ({start_d.year - birth_year})"
            else:
                end_d = dt.date.fromisoformat(d2_str) if d2_str else start_d
                if is_instance_date:
                    yearly = False
        except ValueError:
            return None

    if end_d < start_d:
        end_d = start_d

    delta = 0 if start_d <= today <= end_d else ((start_d - today).days if start_d > today else (end_d - today).days)
    return {
        "rel": rel,
        "line": line_no,
        "raw": raw,
        "sync_id": sync_id,
        "status": status,
        "start": start_d.isoformat(),
        "end": end_d.isoformat(),
        "start_date": start_d,
        "end_date": end_d,
        "delta": delta,
        "time": time_str,
        "kind": kind,
        "subkind": subkind,
        "what": clean_what,
        "raw_what": rest,
        "is_local": is_local,
        "force_sync": force_sync,
        "layer_override": layer_override,
        "yearly": yearly,
    }


def _norm_todo_compare(text):
    """Normalize Markdown task text for resilient matching when line numbers shift."""
    s = str(text or "")
    s = _SYNC_MARKER_RX.sub(" ", s)
    s = re.sub(r"(?:^|\s)#(?:local|sync)(?=\s|$)", " ", s, flags=re.I)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = s.replace("**", "").replace("`", "").strip()
    s = re.sub(r"^\d{4}-\d{2}-\d{2}(?:\.\.\d{4}-\d{2}-\d{2})?\s+", "", s)
    s = re.sub(r"^\d{1,2}:\d{2}(?:-\d{1,2}:\d{2})?\s+", "", s)
    s = re.sub(r"^\[[a-zA-Z0-9_:-]+\]\s*", "", s)
    s = re.sub(r"\s*:\s*$", "", s)
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s


def _validate_brain_rel_path(brain, rel):
    """Validate `rel` is an existing `.md` file strictly inside `brain/` and outside `_atlas`/`_secrets`/`_archive`."""
    if not rel or not isinstance(rel, str):
        return None, "missing file path"
    clean = rel.strip().replace("\\", "/")
    if clean.startswith("brain/"):
        clean = clean[6:]
    if not clean or clean.startswith(("/", "~")) or ":" in clean:
        return None, "absolute or invalid path rejected"
    parts = [p for p in clean.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None, "path traversal rejected"
    if parts[0].startswith(".") or parts[0] in ("_atlas", "_secrets", "_archive", "node_modules", "__pycache__"):
        return None, "protected directory rejected"
    norm_rel = "/".join(parts)
    if not norm_rel.lower().endswith(".md"):
        return None, "only Markdown (.md) files can be modified"
    brain_real = os.path.realpath(brain)
    target_full = os.path.join(brain, *parts)
    target_real = os.path.realpath(target_full)
    if target_real != brain_real and not target_real.startswith(brain_real + os.sep):
        return None, "symlink or path escape outside brain rejected"
    rel_after_real = os.path.relpath(target_real, brain_real).replace("\\", "/")
    first_seg = rel_after_real.split("/", 1)[0]
    if first_seg.startswith(".") or first_seg in ("_atlas", "_secrets", "_archive"):
        return None, "protected target rejected"
    if not os.path.isfile(target_real):
        return None, f"file not found: {norm_rel}"
    return (norm_rel, target_real), None


def find_checkbox_lines(lines):
    """Yield `(idx_0based, box_char, rest_text)` for all Markdown checkbox lines outside frontmatter & code fences."""
    in_fm = False
    fence_marker = None
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if idx == 0 and stripped == "---":
            in_fm = True
            continue
        if in_fm:
            if stripped in ("---", "..."):
                in_fm = False
            continue
        m_fence = _FENCE_RX.match(line)
        if m_fence:
            marker = m_fence.group(1)
            if fence_marker is None:
                fence_marker = marker[0]
            elif marker[0] == fence_marker:
                fence_marker = None
            continue
        if fence_marker is not None:
            continue
        m_cb = _CHECKBOX_LINE_RX.match(line)
        if m_cb:
            yield idx, m_cb.group(2), m_cb.group(3)


def _is_readonly_calendar_md(lines):
    """Return True if YAML frontmatter declares `cal_mode: read-only` (external mirror, never mutate locally)."""
    if not lines or lines[0].strip() != "---":
        return False
    for line in lines[1:]:
        s = line.strip()
        if s in ("---", "..."):
            break
        if ":" not in s:
            continue
        k, v = s.split(":", 1)
        if k.strip().lower() == "cal_mode":
            val = v.split("#", 1)[0].strip().strip("\"'").lower()
            return val in ("read-only", "readonly")
    return False


@contextlib.contextmanager
def brain_write_lock(brain, timeout=5.0):
    """Serialize read-modify-write calendar/to-do mutations across threads and processes (re-entrant per thread, stdlib only, bounded timeout)."""
    lock_fh = None
    locked_mode = None
    eff_timeout = max(0.05, float(timeout))
    deadline = time.monotonic() + eff_timeout
    with _THREAD_WRITE_LOCK:
        cache_dir = os.path.join(brain, "_atlas", "cache")
        os.makedirs(cache_dir, exist_ok=True)
        lock_path = os.path.join(cache_dir, ".todo.lock")
        lock_key = os.path.normcase(os.path.realpath(lock_path))
        held = getattr(_THREAD_WRITE_LOCK_STATE, "depths", None)
        if held is None:
            held = {}
            _THREAD_WRITE_LOCK_STATE.depths = held
        if held.get(lock_key, 0) > 0:
            held[lock_key] += 1
            try:
                yield
            finally:
                held[lock_key] -= 1
                if held[lock_key] <= 0:
                    held.pop(lock_key, None)
            return
        lock_fh = open(lock_path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                lock_fh.seek(0)
                if os.path.getsize(lock_path) == 0:
                    lock_fh.write(b"0")
                    lock_fh.flush()
                    lock_fh.seek(0)
                while True:
                    try:
                        lock_fh.seek(0)
                        msvcrt.locking(lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
                        locked_mode = "nt"
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(
                                f"Timed out after {eff_timeout:.2f}s waiting for brain write lock: {lock_path}"
                            )
                        time.sleep(0.05)
            else:
                import fcntl
                while True:
                    try:
                        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked_mode = "posix"
                        break
                    except OSError as exc:
                        if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                            raise
                        if time.monotonic() >= deadline:
                            raise TimeoutError(
                                f"Timed out after {eff_timeout:.2f}s waiting for brain write lock: {lock_path}"
                            )
                        time.sleep(0.02)
        except Exception:
            try:
                lock_fh.close()
            except OSError:
                pass
            raise
        held[lock_key] = 1
        try:
            yield
        finally:
            held[lock_key] = held.get(lock_key, 1) - 1
            if held[lock_key] <= 0:
                held.pop(lock_key, None)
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


def _atomic_write_text(target_real, content):
    tmp_path = f"{target_real}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, target_real)
        return None
    except OSError as exc:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        return f"cannot write file: {exc}"


def parse_target_date(spec, today=None):
    """Parse `YYYY-MM-DD`, `DD.MM.YYYY`, `+Nd`, `+Nw`, natural weekdays (`montag..sonntag`, `mon..sun`, `next mon`), or aliases (`today`/`heute`, `tomorrow`/`morgen`) strictly."""
    today = today or dt.date.today()
    raw = re.sub(r"\s+", " ", str(spec or "").strip().lower())
    if not raw:
        raise ValueError("missing target date (expected YYYY-MM-DD, DD.MM.YYYY, +Nd, or weekday)")
    if raw in ("today", "heute", "0d", "+0d"):
        return today.isoformat()
    if raw in ("tomorrow", "morgen"):
        return (today + dt.timedelta(days=1)).isoformat()
    if raw in ("übermorgen", "uebermorgen", "day-after-tomorrow"):
        return (today + dt.timedelta(days=2)).isoformat()
    m_rel = re.fullmatch(r"\+?(\d+)\s*([dwm]?)", raw)
    if m_rel:
        n = int(m_rel.group(1))
        unit = m_rel.group(2) or "d"
        days = n * (7 if unit == "w" else (30 if unit == "m" else 1))
        return (today + dt.timedelta(days=days)).isoformat()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        try:
            return dt.date.fromisoformat(raw).isoformat()
        except ValueError as exc:
            raise ValueError(f"invalid ISO date '{spec}'") from exc
    m_de = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", raw)
    if m_de:
        try:
            return dt.date(int(m_de.group(3)), int(m_de.group(2)), int(m_de.group(1))).isoformat()
        except ValueError as exc:
            raise ValueError(f"invalid DD.MM.YYYY date '{spec}'") from exc
    m_wd = re.fullmatch(r"(?:(next\s+week|nächste\s+woche|naechste\s+woche|next|nächste[nr]?|naechste[nr]?|kommende[nr]?|am|on)\s+)?([a-zäöüß]+)", raw)
    if m_wd and m_wd.group(2) in _WEEKDAY_ALIASES:
        prefix = m_wd.group(1) or ""
        target_wd = _WEEKDAY_ALIASES[m_wd.group(2)]
        delta = (target_wd - today.weekday()) % 7
        if delta == 0:
            delta = 7
        if "week" in prefix or "woche" in prefix:
            # Always land in next calendar week (Mon..Sun following current week)
            days_to_next_mon = 7 - today.weekday()
            delta = days_to_next_mon + target_wd
        return (today + dt.timedelta(days=delta)).isoformat()
    raise ValueError(
        f"invalid target date '{spec}' (expected YYYY-MM-DD, DD.MM.YYYY, +Nd, +Nw, today, tomorrow, or weekday)"
    )


def _find_frontmatter_due_lines(lines):
    """Yield `(idx_0based, indent_dash_prefix, inner_value)` for `- ...` items under `due:` in YAML frontmatter."""
    if not lines or lines[0].strip() != "---":
        return
    in_due = False
    for idx in range(1, len(lines)):
        line = lines[idx]
        stripped = line.strip()
        if stripped in ("---", "..."):
            break
        if not stripped or stripped.startswith("#"):
            continue
        m_key = re.match(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$", line)
        if m_key and not line.startswith((" ", "\t", "-")):
            in_due = m_key.group(1).lower() == "due"
            continue
        if in_due:
            m_item = re.match(r"^(\s*-\s+)(.+?)\s*$", line)
            if m_item:
                val = m_item.group(2).strip().strip("\"'")
                yield idx, m_item.group(1), val


def _match_line_index(candidates, line_no=None, want_norm=""):
    """Pick the best 0-based line index from `[(idx, norm_text), ...]` using `line_no` and/or `want_norm`."""
    by_idx = dict(candidates)
    chosen_idx = None
    if line_no is not None and int(line_no) > 0:
        ln_idx = int(line_no) - 1
        if ln_idx in by_idx:
            rest_norm = by_idx[ln_idx]
            if not want_norm or want_norm in rest_norm or rest_norm in want_norm:
                chosen_idx = ln_idx
    if chosen_idx is None and want_norm:
        exact_hits = [idx for idx, r_norm in candidates if r_norm == want_norm]
        if len(exact_hits) == 1:
            chosen_idx = exact_hits[0]
        elif len(exact_hits) > 1 and line_no is not None and int(line_no) > 0:
            target_0 = int(line_no) - 1
            chosen_idx = min(exact_hits, key=lambda i: abs(i - target_0))
        else:
            sub_hits = [idx for idx, r_norm in candidates if want_norm in r_norm or r_norm in want_norm]
            if len(sub_hits) == 1:
                chosen_idx = sub_hits[0]
            elif len(sub_hits) > 1 and line_no is not None and int(line_no) > 0:
                target_0 = int(line_no) - 1
                chosen_idx = min(sub_hits, key=lambda i: abs(i - target_0))
    return chosen_idx


def _insert_into_timeline_lines(lines, entry_line, target_date_iso):
    """Insert `entry_line` chronologically under `## Timeline` in `calendar/README.md` lines."""
    tl_idx = None
    next_sec_idx = len(lines)
    for i, ln in enumerate(lines):
        if ln.startswith("## ") and "timeline" in ln.lower():
            tl_idx = i
            for j in range(i + 1, len(lines)):
                if lines[j].startswith("## "):
                    next_sec_idx = j
                    break
            break
    if tl_idx is None:
        if lines and lines[-1].strip() != "":
            lines.append("")
        lines.extend(["## Timeline", "", entry_line])
        return len(lines)

    insert_at = next_sec_idx
    last_item_idx = None
    for k in range(tl_idx + 1, next_sec_idx):
        m_d = re.match(r"^\s*-\s*(?:\[[ xX-]\]\s*)?(\d{4}-\d{2}-\d{2})\b", lines[k])
        if m_d:
            last_item_idx = k
            if m_d.group(1) > target_date_iso:
                insert_at = k
                break
    else:
        if last_item_idx is not None:
            insert_at = last_item_idx + 1
        else:
            insert_at = next_sec_idx
            while insert_at > tl_idx + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
    lines.insert(insert_at, entry_line)
    return insert_at + 1


def _insert_into_open_todos_lines(lines, entry_line):
    """Insert `entry_line` under `## Open To-Dos` (creating the section if absent) and return 1-based line number."""
    todo_sec = None
    insert_at = len(lines)
    for i, line in enumerate(lines):
        if line.startswith("## ") and any(w in line.lower() for w in ("to-do", "todo", "aufgaben", "backlog")):
            todo_sec = i
            insert_at = len(lines)
            for j in range(i + 1, len(lines)):
                if lines[j].startswith("## "):
                    insert_at = j
                    break
            break
    if todo_sec is None:
        if lines and lines[-1].strip() != "":
            lines.append("")
        lines.extend(["## Open To-Dos", "", entry_line])
        return len(lines)
    while insert_at > todo_sec + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    if insert_at == todo_sec + 1:
        lines.insert(insert_at, "")
        insert_at += 1
    lines.insert(insert_at, entry_line)
    return insert_at + 1


def _ensure_calendar_readme_lines(brain):
    """Load `brain/calendar/README.md` lines, creating a standard skeleton if missing."""
    cal_dir = os.path.join(brain, "calendar")
    os.makedirs(cal_dir, exist_ok=True)
    cal_path = os.path.join(cal_dir, "README.md")
    if os.path.isfile(cal_path):
        with open(cal_path, encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
        return cal_path, raw.splitlines(), raw.endswith("\n")
    default_lines = [
        "---",
        "summary: Central calendar and to-do hub: timeline and open to-dos",
        "tags: [atlas, calendar]",
        "---",
        "# Calendar & To-Dos",
        "",
        "## Timeline",
        "",
        "## Open To-Dos",
        "",
    ]
    return cal_path, default_lines, True


def toggle_todo_in_brain(brain, rel, line_no=None, what="", target_done=None, target_status=None):
    """Safely toggle or set `- [ ]` / `- [x]` / `- [-]` on a task/workout or `due:` frontmatter line in `<BRAIN>/<rel>`.

    Enforces strict path confinement, ignores fenced code blocks, verifies `line_no` / `what`,
    serializes concurrent writes via `brain_write_lock`, and writes atomically with LF line endings.
    """
    with brain_write_lock(brain):
        return _toggle_todo_in_brain_unlocked(
            brain, rel, line_no=line_no, what=what, target_done=target_done, target_status=target_status
        )


def _toggle_todo_in_brain_unlocked(brain, rel, line_no=None, what="", target_done=None, target_status=None):
    validated, err = _validate_brain_rel_path(brain, rel)
    if err:
        return {"ok": False, "error": err, "code": 400}
    norm_rel, target_real = validated
    if line_no is not None:
        try:
            int(line_no)
        except (TypeError, ValueError):
            return {"ok": False, "error": "invalid line number", "code": 400}
    try:
        with open(target_real, encoding="utf-8", errors="replace") as fh:
            raw_content = fh.read()
    except OSError as exc:
        return {"ok": False, "error": f"cannot read file: {exc}", "code": 500}

    had_trailing_nl = raw_content.endswith("\n")
    lines = raw_content.splitlines()
    if _is_readonly_calendar_md(lines):
        return {"ok": False, "error": f"{norm_rel} is a read-only calendar layer (`cal_mode: read-only`) and cannot be modified locally", "code": 403}
    want_norm = _norm_todo_compare(what) if what else ""

    checkboxes = list(find_checkbox_lines(lines))
    cb_candidates = [(idx, _norm_todo_compare(rest)) for idx, _b, rest in checkboxes]
    chosen_idx = None if (line_no is not None and int(line_no) == 0) else _match_line_index(cb_candidates, line_no=line_no, want_norm=want_norm)

    if chosen_idx is not None:
        orig_line = lines[chosen_idx]
        m_cb = _CHECKBOX_LINE_RX.match(orig_line)
        if not m_cb:
            return {"ok": False, "error": "target line is not a Markdown checkbox", "code": 400}
        prefix, cur_box, suffix = m_cb.group(1), m_cb.group(2), m_cb.group(3)
        if target_status in ("done", "skipped", "open"):
            eff_status = target_status
        elif target_done is None:
            eff_status = "open" if cur_box.lower() == "x" else "done"
        else:
            eff_status = "done" if bool(target_done) else "open"
        new_box = {"done": "x", "skipped": "-", "open": " "}[eff_status]
        lines[chosen_idx] = f"{prefix}[{new_box}]{suffix}"
        new_content = "\n".join(lines) + ("\n" if had_trailing_nl or raw_content else "")
        w_err = _atomic_write_text(target_real, new_content)
        if w_err:
            return {"ok": False, "error": w_err, "code": 500}
        return {
            "ok": True,
            "rel": norm_rel,
            "line": chosen_idx + 1,
            "done": eff_status == "done",
            "status": eff_status,
        }

    # Fallback for `due:` frontmatter items (`line_no` is None or 0)
    if line_no in (None, 0):
        fm_items = list(_find_frontmatter_due_lines(lines))
        fm_candidates = [(idx, _norm_todo_compare(re.sub(r"^\[[ xX-]\]\s*", "", val))) for idx, _p, val in fm_items]
        fm_idx = _match_line_index(fm_candidates, line_no=None, want_norm=want_norm)
        if fm_idx is not None:
            fm_by_idx = {idx: (pref, val) for idx, pref, val in fm_items}
            pref, val = fm_by_idx[fm_idx]
            m_box = re.match(r"^\[([ xX-])\]\s*(.+)$", val)
            cur_b = m_box.group(1).lower() if m_box else " "
            clean_val = m_box.group(2).strip() if m_box else val
            if target_status in ("done", "skipped", "open"):
                eff_status = target_status
            elif target_done is None:
                eff_status = "open" if cur_b == "x" else "done"
            else:
                eff_status = "done" if bool(target_done) else "open"
            if eff_status == "open":
                lines[fm_idx] = f"{pref}{clean_val}"
            else:
                box_ch = "x" if eff_status == "done" else "-"
                safe_val = clean_val.replace('"', "'")
                lines[fm_idx] = f'{pref}"[{box_ch}] {safe_val}"'
            new_content = "\n".join(lines) + ("\n" if had_trailing_nl or raw_content else "")
            w_err = _atomic_write_text(target_real, new_content)
            if w_err:
                return {"ok": False, "error": w_err, "code": 500}
            return {
                "ok": True,
                "rel": norm_rel,
                "line": fm_idx + 1,
                "done": eff_status == "done",
                "status": eff_status,
            }

    if not checkboxes:
        return {"ok": False, "error": f"no toggleable checkbox found in {norm_rel}", "code": 404}
    return {"ok": False, "error": "matching checkbox line not found", "code": 404}


def reschedule_task_in_brain(brain, rel, target_date_spec, line_no=None, what="", today=None):
    """Move/reschedule a dated `[todo]`/`due:` item or promote an undated `Open To-Do` onto `target_date_spec`."""
    with brain_write_lock(brain):
        return _reschedule_task_in_brain_unlocked(
            brain, rel, target_date_spec, line_no=line_no, what=what, today=today
        )


def _reschedule_task_in_brain_unlocked(brain, rel, target_date_spec, line_no=None, what="", today=None):
    try:
        target_iso = parse_target_date(target_date_spec, today=today)
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "code": 400}

    validated, err = _validate_brain_rel_path(brain, rel)
    if err:
        return {"ok": False, "error": err, "code": 400}
    norm_rel, target_real = validated
    try:
        with open(target_real, encoding="utf-8", errors="replace") as fh:
            raw_content = fh.read()
    except OSError as exc:
        return {"ok": False, "error": f"cannot read file: {exc}", "code": 500}

    had_trailing_nl = raw_content.endswith("\n")
    lines = raw_content.splitlines()
    if _is_readonly_calendar_md(lines):
        return {"ok": False, "error": f"{norm_rel} is a read-only calendar layer (`cal_mode: read-only`) and cannot be modified locally", "code": 403}
    want_norm = _norm_todo_compare(what) if what else ""

    checkboxes = list(find_checkbox_lines(lines))
    cb_candidates = [(idx, _norm_todo_compare(rest)) for idx, _b, rest in checkboxes]
    chosen_idx = None if (line_no is not None and int(line_no) == 0) else _match_line_index(cb_candidates, line_no=line_no, want_norm=want_norm)

    if chosen_idx is not None:
        m_cb = _CHECKBOX_LINE_RX.match(lines[chosen_idx])
        prefix, rest = m_cb.group(1), m_cb.group(3).strip()
        m_dated = re.match(r"^(\d{4}-\d{2}-\d{2})(?:\.\.(\d{4}-\d{2}-\d{2}))?\s+(.*)$", rest)
        if m_dated:
            old_s = dt.date.fromisoformat(m_dated.group(1))
            new_s = dt.date.fromisoformat(target_iso)
            tail = m_dated.group(3).strip()
            if m_dated.group(2):
                old_e = dt.date.fromisoformat(m_dated.group(2))
                new_e = (new_s + (old_e - old_s)).isoformat()
                date_tok = f"{target_iso}..{new_e}"
            else:
                date_tok = target_iso
            new_line = f"{prefix}[ ] {date_tok} {tail}"
            if norm_rel == "calendar/README.md":
                lines.pop(chosen_idx)
                new_ln = _insert_into_timeline_lines(lines, new_line, target_iso)
            else:
                lines[chosen_idx] = new_line
                new_ln = chosen_idx + 1
            new_content = "\n".join(lines) + ("\n" if had_trailing_nl or raw_content else "")
            w_err = _atomic_write_text(target_real, new_content)
            if w_err:
                return {"ok": False, "error": w_err, "code": 500}
            return {"ok": True, "rel": norm_rel, "line": new_ln, "date": target_iso, "promoted": False}

        # Undated checkbox -> strip `[high|med|low]` and schedule onto `target_iso`
        clean_task = re.sub(r"^\[(?:high|med|low)\]\s*", "", rest, flags=re.I).strip()
        if not re.match(r"^\[[a-zA-Z]+(?::[a-zA-Z0-9_-]+)?\]\s+", clean_task):
            dated_tail = f"[todo] {clean_task}"
        else:
            dated_tail = clean_task

        if norm_rel == "calendar/README.md":
            lines.pop(chosen_idx)
            entry_line = f"- [ ] {target_iso} {dated_tail}"
            new_ln = _insert_into_timeline_lines(lines, entry_line, target_iso)
            new_content = "\n".join(lines) + ("\n" if had_trailing_nl or raw_content else "")
            w_err = _atomic_write_text(target_real, new_content)
            if w_err:
                return {"ok": False, "error": w_err, "code": 500}
            return {"ok": True, "rel": norm_rel, "line": new_ln, "date": target_iso, "promoted": True}

        # Undated checkbox in another brain page -> date it in-place AND add to `calendar/README.md` Timeline
        lines[chosen_idx] = f"{prefix}[ ] {target_iso} {dated_tail}"
        new_content = "\n".join(lines) + ("\n" if had_trailing_nl or raw_content else "")
        w_err = _atomic_write_text(target_real, new_content)
        if w_err:
            return {"ok": False, "error": w_err, "code": 500}
        cal_path, cal_lines, cal_nl = _ensure_calendar_readme_lines(brain)
        ref_suffix = "" if norm_rel in dated_tail else f" ({norm_rel})"
        cal_entry = f"- [ ] {target_iso} {dated_tail}{ref_suffix}"
        clean_norm = _norm_todo_compare(clean_task)
        existing_ln = next(
            (i + 1 for i, ln in enumerate(cal_lines) if clean_norm in _norm_todo_compare(ln) and target_iso in ln),
            None,
        )
        if existing_ln is None:
            cal_ln = _insert_into_timeline_lines(cal_lines, cal_entry, target_iso)
            w_err2 = _atomic_write_text(cal_path, "\n".join(cal_lines) + ("\n" if cal_nl else "\n"))
            if w_err2:
                return {"ok": False, "error": w_err2, "code": 500}
        else:
            cal_ln = existing_ln
        return {"ok": True, "rel": "calendar/README.md", "line": cal_ln, "source_rel": norm_rel, "date": target_iso, "promoted": True}

    # Frontmatter `due:` fallback
    if line_no in (None, 0):
        fm_items = list(_find_frontmatter_due_lines(lines))
        fm_candidates = [(idx, _norm_todo_compare(re.sub(r"^\[[ xX-]\]\s*", "", val))) for idx, _p, val in fm_items]
        fm_idx = _match_line_index(fm_candidates, line_no=None, want_norm=want_norm)
        if fm_idx is not None:
            fm_by_idx = {idx: (pref, val) for idx, pref, val in fm_items}
            pref, val = fm_by_idx[fm_idx]
            unboxed = re.sub(r"^\[[ xX-]\]\s*", "", val).strip()
            m_d = re.match(r"^(\d{4}-\d{2}-\d{2})(?:\.\.(\d{4}-\d{2}-\d{2}))?\s+(.*)$", unboxed)
            if not m_d:
                return {"ok": False, "error": f"frontmatter due entry has no movable YYYY-MM-DD date: {val}", "code": 400}
            old_s = dt.date.fromisoformat(m_d.group(1))
            new_s = dt.date.fromisoformat(target_iso)
            if m_d.group(2):
                old_e = dt.date.fromisoformat(m_d.group(2))
                date_tok = f"{target_iso}..{(new_s + (old_e - old_s)).isoformat()}"
            else:
                date_tok = target_iso
            lines[fm_idx] = f"{pref}{date_tok} {m_d.group(3).strip()}"
            new_content = "\n".join(lines) + ("\n" if had_trailing_nl or raw_content else "")
            w_err = _atomic_write_text(target_real, new_content)
            if w_err:
                return {"ok": False, "error": w_err, "code": 500}
            return {"ok": True, "rel": norm_rel, "line": fm_idx + 1, "date": target_iso, "promoted": False}

    return {"ok": False, "error": "matching task not found", "code": 404}


def unschedule_todo_in_brain(brain, rel, line_no=None, what="", prio="med"):
    """Move a dated `[todo]` out of `## Timeline` into the undated `## Open To-Dos` backlog.

    Refuses hard `[deadline]` / frontmatter `due:` items so legal/contract deadlines are never stripped
    of their dates by accident. Strips any `<!-- g:... -->` sync tag so external calendars clean up on push.
    """
    with brain_write_lock(brain):
        return _unschedule_todo_in_brain_unlocked(brain, rel, line_no=line_no, what=what, prio=prio)


def _unschedule_todo_in_brain_unlocked(brain, rel, line_no=None, what="", prio="med"):
    validated, err = _validate_brain_rel_path(brain, rel)
    if err:
        return {"ok": False, "error": err, "code": 400}
    norm_rel, target_real = validated
    if line_no is not None and int(line_no) == 0:
        return {"ok": False, "error": "frontmatter `due:` deadlines cannot be unscheduled — mark done, skip, or move", "code": 400}
    try:
        with open(target_real, encoding="utf-8", errors="replace") as fh:
            raw_content = fh.read()
    except OSError as exc:
        return {"ok": False, "error": f"cannot read file: {exc}", "code": 500}

    had_trailing_nl = raw_content.endswith("\n")
    lines = raw_content.splitlines()
    if _is_readonly_calendar_md(lines):
        return {"ok": False, "error": f"{norm_rel} is a read-only calendar layer (`cal_mode: read-only`) and cannot be modified locally", "code": 403}
    want_norm = _norm_todo_compare(what) if what else ""
    checkboxes = list(find_checkbox_lines(lines))
    cb_candidates = [(idx, _norm_todo_compare(rest)) for idx, _b, rest in checkboxes]
    chosen_idx = _match_line_index(cb_candidates, line_no=line_no, want_norm=want_norm)
    if chosen_idx is None:
        return {"ok": False, "error": "matching dated todo not found", "code": 404}

    m_cb = _CHECKBOX_LINE_RX.match(lines[chosen_idx])
    prefix, rest = m_cb.group(1), m_cb.group(3).strip()
    m_dated = re.match(r"^(\d{4}-\d{2}-\d{2})(?:\.\.\d{4}-\d{2}-\d{2})?\s+(?:\d{1,2}:\d{2}(?:-\d{1,2}:\d{2})?\s+)?(.*)$", rest)
    if not m_dated:
        return {"ok": False, "error": "task is already undated", "code": 400}
    tail = m_dated.group(2).strip()
    m_kind = re.match(r"^\[([a-zA-Z]+)(?::[a-zA-Z0-9_-]+)?\]\s*(.*)$", tail)
    if m_kind:
        k_lower = m_kind.group(1).lower()
        if k_lower != "todo":
            return {
                "ok": False,
                "error": f"[{k_lower}] items cannot be unscheduled into backlog (only [todo] items)",
                "code": 400,
            }
        clean_task = m_kind.group(2).strip()
    else:
        clean_task = tail
    clean_task = _SYNC_MARKER_RX.sub(" ", clean_task).strip()
    clean_task = re.sub(r"(?:^|\s)#(?:local|sync)(?=\s|$)", " ", clean_task, flags=re.I).strip()
    clean_task = _ORIG_DATE_RX.sub("", clean_task).strip()
    clean_task = re.sub(r"\s+", " ", clean_task).strip()
    eff_prio = prio.lower() if str(prio or "").lower() in ("high", "med", "low") else "med"
    entry = f"- [ ] [{eff_prio}] {clean_task}"

    if norm_rel == "calendar/README.md":
        lines.pop(chosen_idx)
        new_ln = _insert_into_open_todos_lines(lines, entry)
        new_content = "\n".join(lines) + ("\n" if had_trailing_nl or raw_content else "")
        w_err = _atomic_write_text(target_real, new_content)
        if w_err:
            return {"ok": False, "error": w_err, "code": 500}
        return {"ok": True, "rel": "calendar/README.md", "line": new_ln, "entry": entry, "text": clean_task}

    if norm_rel.startswith("calendar/"):
        lines.pop(chosen_idx)
        new_content = "\n".join(lines) + ("\n" if had_trailing_nl or raw_content else "")
        w_err = _atomic_write_text(target_real, new_content)
        if w_err:
            return {"ok": False, "error": w_err, "code": 500}
        cal_path, cal_lines, cal_nl = _ensure_calendar_readme_lines(brain)
        new_ln = _insert_into_open_todos_lines(cal_lines, entry)
        w_err2 = _atomic_write_text(cal_path, "\n".join(cal_lines) + ("\n" if cal_nl else "\n"))
        if w_err2:
            return {"ok": False, "error": w_err2, "code": 500}
        return {"ok": True, "rel": "calendar/README.md", "line": new_ln, "entry": entry, "text": clean_task}

    # Checklist file outside calendar/: strip date in-place
    lines[chosen_idx] = f"{prefix}[ ] [{eff_prio}] {clean_task}"
    new_content = "\n".join(lines) + ("\n" if had_trailing_nl or raw_content else "")
    w_err = _atomic_write_text(target_real, new_content)
    if w_err:
        return {"ok": False, "error": w_err, "code": 500}
    return {"ok": True, "rel": norm_rel, "line": chosen_idx + 1, "entry": lines[chosen_idx], "text": clean_task}


def _load_freebusy_excluded_layers(brain):
    """Lightweight read of `brain/calendar/sync.yaml` returning filenames/layer-ids with `freebusy: false` or `mode: ignore`."""
    excl = set()
    p = os.path.join(brain, "calendar", "sync.yaml")
    if not os.path.isfile(p):
        return excl
    try:
        with open(p, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return excl
    cur = {}
    in_layers = False

    def _flush(entry):
        if not entry:
            return
        mode = str(entry.get("mode") or "").strip().lower()
        fb = str(entry.get("freebusy") or "").strip().lower()
        dk = str(entry.get("default_kind") or "").strip().lower()
        if mode == "ignore" or fb in ("false", "0", "no", "off") or (not fb and dk == "birthday"):
            for k in ("file", "id"):
                v = str(entry.get(k) or "").strip()
                if v:
                    excl.add(v)
                    excl.add(f"calendar/{v}" if k == "file" and "/" not in v else v)

    for raw in lines:
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        if re.match(r"^layers\s*:", raw):
            in_layers = True
            continue
        if in_layers and not raw.startswith((" ", "\t")):
            _flush(cur)
            cur = {}
            in_layers = False
            continue
        if not in_layers:
            continue
        m_item = re.match(r"^\s*-\s+([A-Za-z0-9_-]+)\s*:\s*(.*)$", raw)
        if m_item:
            _flush(cur)
            cur = {m_item.group(1).strip(): m_item.group(2).split("#", 1)[0].strip().strip("\"'")}
            continue
        m_kv = re.match(r"^\s+([A-Za-z0-9_-]+)\s*:\s*(.*)$", raw)
        if m_kv and cur:
            cur[m_kv.group(1).strip()] = m_kv.group(2).split("#", 1)[0].strip().strip("\"'")
    _flush(cur)
    return excl


def _collect_brain_calendar_items(brain, today=None):
    """Collect parsed timeline items across `brain/calendar/*.md` plus undated open to-dos and `freebusy: false` layers."""
    ref_today = today or dt.date.today()
    excl_fb = _load_freebusy_excluded_layers(brain)
    excl_norm = {x.lower() for x in excl_fb}
    cal_dir = os.path.join(brain, "calendar")
    items = []
    undated = []
    if not os.path.isdir(cal_dir):
        return items, undated, excl_fb
    for fn in sorted(os.listdir(cal_dir)):
        if not fn.lower().endswith(".md"):
            continue
        rel = f"calendar/{fn}"
        full = os.path.join(cal_dir, fn)
        try:
            with open(full, encoding="utf-8", errors="replace") as fh:
                lines = fh.read().splitlines()
        except OSError:
            continue
        layer_id = os.path.splitext(fn)[0]
        is_excl = fn.lower() in excl_norm or rel.lower() in excl_norm or layer_id.lower() in excl_norm
        in_open_todos = False
        in_fence = False
        for idx, raw_ln in enumerate(lines, start=1):
            stripped = raw_ln.strip()
            if stripped.startswith(("```", "~~~")):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            if stripped.startswith("## "):
                in_open_todos = any(w in stripped.lower() for w in ("to-do", "todo", "aufgaben", "backlog"))
                continue
            parsed = parse_timeline_line(raw_ln, rel=rel, line_no=idx, today=ref_today)
            if parsed is not None:
                parsed["layer"] = layer_id
                parsed["freebusy"] = not is_excl
                m_orig = _ORIG_DATE_RX.search(parsed.get("what") or "")
                parsed["orig_date"] = m_orig.group(1) if m_orig else ""
                items.append(parsed)
                continue
            if in_open_todos:
                m_cb = _CHECKBOX_LINE_RX.match(raw_ln)
                if m_cb and m_cb.group(2) == " ":
                    rest_txt = m_cb.group(3).strip()
                    if rest_txt and not DATE_LINE_RX.match(raw_ln):
                        undated.append({
                            "rel": rel,
                            "line": idx,
                            "what": rest_txt,
                            "status": "open",
                            "kind": "todo",
                            "layer": layer_id,
                        })
    return items, undated, excl_fb


def _day_load_metrics(cal_items, target_day, excl_norm):
    """Return `(is_blocked, busy_score, open_todo_count)` for `target_day` (`dt.date`), ignoring excluded/`freebusy: false` items."""
    blocked = False
    busy_score = 0
    todo_count = 0
    for it in (cal_items or []):
        if it.get("status") not in ("open", None, ""):
            continue
        if it.get("freebusy") is False:
            continue
        if excl_norm:
            it_rel = str(it.get("rel") or "").replace("\\", "/").lower()
            it_layer = str(it.get("layer") or it.get("layer_id") or "").lower()
            if (
                it_rel in excl_norm
                or os.path.basename(it_rel) in excl_norm
                or (it_layer and it_layer in excl_norm)
            ):
                continue
        s_d = it.get("start")
        e_d = it.get("end") or s_d
        if isinstance(s_d, str):
            try:
                s_d = dt.date.fromisoformat(s_d[:10])
            except ValueError:
                continue
        if isinstance(e_d, str):
            try:
                e_d = dt.date.fromisoformat(e_d[:10])
            except ValueError:
                e_d = s_d
        if not (s_d <= target_day <= e_d):
            continue
        k = str(it.get("kind") or "")
        if k == "birthday":
            continue
        if k == "blocked":
            blocked = True
            continue
        if k == "todo":
            todo_count += 1
        if k in ("event", "workout", "todo", "deadline") and it.get("time"):
            busy_score += 2
        elif k in ("event", "workout", "goal", "todo", "deadline"):
            busy_score += 1
    return blocked, busy_score, todo_count


def _norm_excl_set(excluded_layers):
    excl_norm = set()
    for ex in (excluded_layers or ()):
        s_ex = str(ex or "").strip().replace("\\", "/").lower()
        if s_ex:
            excl_norm.add(s_ex)
            excl_norm.add(os.path.basename(s_ex))
            if s_ex.endswith(".md"):
                excl_norm.add(os.path.basename(s_ex)[:-3])
    return excl_norm


def pick_auto_todo_date(
    brain,
    today=None,
    priority="med",
    excluded_layers=None,
    daily_cap=4,
    horizon_days=14,
):
    """Pick the best free ISO date (`YYYY-MM-DD`) for `todo add --to auto` / `require_todo_date: true`.

    Uses `suggest_free_days()`, strictly avoids `[blocked]` days, respects `freebusy: false` layers
    and a per-day open-to-do cap (`daily_cap`), and adapts to `priority` (`high` / `med` / `low`).
    """
    ref_today = today or dt.date.today()
    eff_prio = str(priority or "med").strip().lower()
    if eff_prio not in ("high", "med", "low"):
        eff_prio = "med"
    cap = max(1, int(daily_cap or 4))
    horizon = max(2, int(horizon_days or 14))

    items, _undated, fb_excl = _collect_brain_calendar_items(brain, today=ref_today)
    merged_excl = set(fb_excl)
    if excluded_layers:
        merged_excl.update(excluded_layers)
    excl_norm = _norm_excl_set(merged_excl)

    # Evaluate today + upcoming days from suggest_free_days()
    today_blocked, today_busy, today_todos = _day_load_metrics(items, ref_today, excl_norm)
    free_future = suggest_free_days(
        items,
        today=ref_today,
        horizon_days=horizon,
        count=horizon,
        excluded_layers=merged_excl,
    )
    future_rows = []
    for cand in free_future:
        d_obj = dt.date.fromisoformat(cand["date"])
        _blk, b_score, t_cnt = _day_load_metrics(items, d_obj, excl_norm)
        future_rows.append({
            "date": cand["date"],
            "offset": (d_obj - ref_today).days,
            "busy_score": b_score,
            "todo_count": t_cnt,
            "is_weekend": cand["is_weekend"],
        })

    if eff_prio == "high":
        # High priority: take today if not blocked, under cap, and not heavily overloaded
        if not today_blocked and today_todos < cap and today_busy <= 4:
            return ref_today.isoformat()
        under_cap = [r for r in future_rows if r["todo_count"] < cap]
        if under_cap:
            return sorted(under_cap, key=lambda r: (r["offset"], r["busy_score"], r["todo_count"]))[0]["date"]
    elif eff_prio == "med":
        # Medium priority: today only if completely quiet, else lightest free day in near window (1..7d)
        if not today_blocked and today_todos == 0 and today_busy == 0:
            return ref_today.isoformat()
        near_under = [r for r in future_rows if r["offset"] <= 7 and r["todo_count"] < cap]
        if near_under:
            return sorted(near_under, key=lambda r: (r["busy_score"], r["todo_count"], r["offset"]))[0]["date"]
        any_under = [r for r in future_rows if r["todo_count"] < cap]
        if any_under:
            return sorted(any_under, key=lambda r: (r["busy_score"], r["todo_count"], r["offset"]))[0]["date"]
    else:
        # Low priority: lightest non-blocked day across horizon (prefers quietest slot, avoids today)
        any_under = [r for r in future_rows if r["todo_count"] < cap]
        if any_under:
            return sorted(any_under, key=lambda r: (r["busy_score"], r["todo_count"], r["offset"]))[0]["date"]

    # Fallbacks when every day is at cap
    if future_rows:
        return sorted(future_rows, key=lambda r: (r["todo_count"], r["busy_score"], r["offset"]))[0]["date"]
    if not today_blocked:
        return ref_today.isoformat()
    return (ref_today + dt.timedelta(days=1)).isoformat()


def rollover_overdue_todos_in_brain(
    brain,
    today=None,
    policy="rollover_today",
    daily_cap=4,
    horizon_days=14,
    excluded_layers=None,
):
    """Roll overdue open `[todo]` lines in `calendar/README.md` according to `policy`.

    Supported policies:
      - `rollover_today` (default): move overdue `[todo]`s to `today` (100% backward-compatible).
      - `rollover_next_free`: never land on `[blocked]` days; roll onto the next free slot from
        `suggest_free_days()`, respecting `daily_cap` and `freebusy: false` layers.
      - `prompt` / `off`: no-op (returns `moved=[]`).

    Strictly skips `[deadline]`, `[event]`, `[blocked]`, `[goal]`, `[workout]`, and `[birthday]`.
    Appends `(orig YYYY-MM-DD)` so the original due date / procrastination age stays visible.
    """
    eff_policy = str(policy or "rollover_today").strip().lower()
    if eff_policy in ("off", "prompt", "brief_propose", "none"):
        return {"ok": True, "policy": eff_policy, "moved": []}
    if eff_policy not in ("rollover_today", "rollover_next_free"):
        eff_policy = "rollover_today"

    today = today or dt.date.today()
    today_iso = today.isoformat()
    cap = max(1, int(daily_cap or 4))
    horizon = max(2, int(horizon_days or 14))

    with brain_write_lock(brain):
        cal_path = os.path.join(brain, "calendar", "README.md")
        if not os.path.isfile(cal_path):
            return {"ok": True, "policy": eff_policy, "moved": []}
        try:
            with open(cal_path, encoding="utf-8", errors="replace") as fh:
                raw = fh.read()
        except OSError as exc:
            return {"ok": False, "error": str(exc), "policy": eff_policy, "moved": []}
        had_nl = raw.endswith("\n")
        lines = raw.splitlines()
        overdue_entries = []
        for idx, box, rest in find_checkbox_lines(lines):
            if box != " ":
                continue
            s = rest.strip()
            m = re.match(r"^(\d{4}-\d{2}-\d{2})\s+(?:(\d{1,2}:\d{2}(?:-\d{1,2}:\d{2})?)\s+)?\[todo\]\s+(.+)$", s, re.I)
            if not m:
                continue
            orig_iso = m.group(1)
            time_tok = f"{m.group(2)} " if m.group(2) else ""
            if orig_iso >= today_iso:
                continue
            body = m.group(3).strip()
            sync_m = _SYNC_MARKER_RX.search(body)
            sync_tail = f" {sync_m.group(0).strip()}" if sync_m else ""
            body_clean = re.sub(r"\s+", " ", _SYNC_MARKER_RX.sub(" ", body)).strip()
            if not _ORIG_DATE_RX.search(body_clean):
                body_clean = f"{body_clean} (orig {orig_iso})"
            overdue_entries.append((idx, orig_iso, time_tok, body_clean, sync_tail))
        if not overdue_entries:
            return {"ok": True, "policy": eff_policy, "moved": []}

        # Determine target date for each overdue item
        if eff_policy == "rollover_next_free":
            all_items, _undated, fb_excl = _collect_brain_calendar_items(brain, today=today)
            merged_excl = set(fb_excl)
            if excluded_layers:
                merged_excl.update(excluded_layers)
            excl_norm = _norm_excl_set(merged_excl)

            # Build mutable capacity table across [today .. today + horizon]
            today_blocked, today_busy, today_todos = _day_load_metrics(all_items, today, excl_norm)
            free_future = suggest_free_days(
                all_items,
                today=today,
                horizon_days=horizon,
                count=horizon,
                excluded_layers=merged_excl,
            )
            slot_pool = []
            if not today_blocked and today_busy < 4:
                slot_pool.append({
                    "date": today_iso,
                    "offset": 0,
                    "busy_score": today_busy,
                    "todo_count": today_todos,
                })
            for cand in free_future:
                d_obj = dt.date.fromisoformat(cand["date"])
                _blk, b_score, t_cnt = _day_load_metrics(all_items, d_obj, excl_norm)
                slot_pool.append({
                    "date": cand["date"],
                    "offset": (d_obj - today).days,
                    "busy_score": b_score,
                    "todo_count": t_cnt,
                })
            # Prefer earliest slot under daily_cap (tie-break by busy_score)
            slot_pool.sort(key=lambda r: (r["offset"], r["busy_score"], r["todo_count"]))

            def _alloc_next_free_date():
                for slot in slot_pool:
                    if slot["todo_count"] < cap:
                        slot["todo_count"] += 1
                        slot["busy_score"] += 1
                        return slot["date"]
                if slot_pool:
                    chosen = min(slot_pool, key=lambda r: (r["todo_count"], r["busy_score"], r["offset"]))
                    chosen["todo_count"] += 1
                    chosen["busy_score"] += 1
                    return chosen["date"]
                return (today + dt.timedelta(days=1)).isoformat()

            to_move = []
            for idx, orig_iso, time_tok, body_clean, sync_tail in overdue_entries:
                target_iso = _alloc_next_free_date()
                new_line = f"- [ ] {target_iso} {time_tok}[todo] {body_clean}{sync_tail}"
                to_move.append((idx, orig_iso, target_iso, body_clean, new_line))
        else:
            to_move = [
                (idx, orig_iso, today_iso, body_clean, f"- [ ] {today_iso} {time_tok}[todo] {body_clean}{sync_tail}")
                for idx, orig_iso, time_tok, body_clean, sync_tail in overdue_entries
            ]

        for idx, _orig, _tgt, _body, _new in reversed(to_move):
            lines.pop(idx)
        moved = []
        for _idx, orig_iso, target_iso, body_clean, new_line in to_move:
            _insert_into_timeline_lines(lines, new_line, target_iso)
            moved.append({"orig": orig_iso, "date": target_iso, "what": body_clean})
        w_err = _atomic_write_text(cal_path, "\n".join(lines) + ("\n" if had_nl or raw else ""))
        if w_err:
            return {"ok": False, "error": w_err, "policy": eff_policy, "moved": []}
        return {"ok": True, "policy": eff_policy, "moved": moved}


def build_todo_review(brain, days=7, today=None):
    """Build a 0-token weekly task review dict (done vs. open, procrastination aging, collisions & sync conflicts)."""
    ref_today = today or dt.date.today()
    win_days = max(1, int(days or 7))
    win_start = ref_today - dt.timedelta(days=win_days)
    next_7d = ref_today + dt.timedelta(days=7)

    all_items, undated, fb_excl = _collect_brain_calendar_items(brain, today=ref_today)
    excl_norm = _norm_excl_set(fb_excl)

    done_in_window = []
    skipped_in_window = []
    open_todos = []
    overdue = []
    due_today = []
    due_upcoming = []
    procrastinated = []
    blocked_collisions = []

    for it in all_items:
        k = str(it.get("kind") or "")
        st = str(it.get("status") or "open")
        s_str = str(it.get("start") or "")
        try:
            s_d = dt.date.fromisoformat(s_str[:10])
        except ValueError:
            continue
        if k not in ("todo", "deadline"):
            continue
        entry = {
            "date": s_str,
            "kind": k,
            "what": it.get("what") or "",
            "rel": it.get("rel") or "",
            "line": it.get("line") or 0,
            "orig_date": it.get("orig_date") or "",
        }
        if st == "done":
            if win_start <= s_d <= ref_today:
                done_in_window.append(entry)
        elif st == "skipped":
            if win_start <= s_d <= ref_today:
                skipped_in_window.append(entry)
        elif st == "open":
            open_todos.append(entry)
            if s_d < ref_today:
                overdue.append(entry)
            elif s_d == ref_today:
                due_today.append(entry)
            elif s_d <= next_7d:
                due_upcoming.append(entry)

            # Procrastination age from `(orig YYYY-MM-DD)` or overdue start date
            age_anchor = None
            if entry["orig_date"]:
                try:
                    age_anchor = dt.date.fromisoformat(entry["orig_date"])
                except ValueError:
                    age_anchor = None
            elif s_d < ref_today:
                age_anchor = s_d
            if age_anchor is not None and age_anchor < ref_today:
                age_d = (ref_today - age_anchor).days
                procrastinated.append({
                    **entry,
                    "orig_date": age_anchor.isoformat(),
                    "age_days": age_d,
                    "stale": age_d >= 7,
                })

            # Check whether an open [todo] sits on a [blocked] day
            if k == "todo" and s_d >= ref_today:
                is_blk, _bs, _tc = _day_load_metrics(all_items, s_d, excl_norm)
                if is_blk:
                    blocked_collisions.append(entry)

    procrastinated.sort(key=lambda x: (-x["age_days"], x["date"], x["what"]))
    stale_items = [p for p in procrastinated if p["stale"]]
    ages = [p["age_days"] for p in procrastinated]
    max_age = max(ages) if ages else 0
    avg_age = round(sum(ages) / len(ages), 1) if ages else 0.0

    # Optional read-only check of open calendar sync conflicts (fail-open if SQLite absent)
    sync_conflicts = []
    db_path = os.path.join(brain, "_atlas", "cache", "cal_sync.sqlite")
    if os.path.isfile(db_path):
        try:
            import sqlite3
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
            try:
                rows = conn.execute(
                    "SELECT id, kind, date_iso, summary FROM conflicts WHERE status='open' ORDER BY created_at DESC LIMIT 20"
                ).fetchall()
                for r in rows:
                    sync_conflicts.append({
                        "id": str(r[0] or ""),
                        "kind": str(r[1] or ""),
                        "date": str(r[2] or ""),
                        "summary": str(r[3] or ""),
                    })
            finally:
                conn.close()
        except Exception:
            pass

    open_total = len(open_todos) + len(undated)
    denom = len(done_in_window) + len(overdue) + len(due_today)
    comp_rate = round((100.0 * len(done_in_window)) / denom, 1) if denom > 0 else (100.0 if len(done_in_window) > 0 else 0.0)
    free_slots = suggest_free_days(all_items, today=ref_today, horizon_days=7, count=3, excluded_layers=fb_excl)

    return {
        "today": ref_today.isoformat(),
        "window_start": win_start.isoformat(),
        "days": win_days,
        "done_count": len(done_in_window),
        "skipped_count": len(skipped_in_window),
        "open_count": open_total,
        "dated_open_count": len(open_todos),
        "undated_count": len(undated),
        "overdue_count": len(overdue),
        "due_today_count": len(due_today),
        "due_upcoming_count": len(due_upcoming),
        "completion_rate_pct": comp_rate,
        "procrastinated_count": len(procrastinated),
        "stale_count": len(stale_items),
        "max_age_days": max_age,
        "avg_age_days": avg_age,
        "blocked_collisions_count": len(blocked_collisions),
        "open_conflicts_count": len(sync_conflicts),
        "done_items": done_in_window,
        "overdue_items": overdue,
        "undated_items": undated,
        "procrastinated": procrastinated,
        "blocked_collisions": blocked_collisions,
        "sync_conflicts": sync_conflicts,
        "suggested_free_days": free_slots,
    }


def format_todo_review_md(review):
    """Render the `build_todo_review()` dictionary as compact German Markdown (0 LLM tokens)."""
    if not isinstance(review, dict):
        return ""
    lines = [
        f"## Wochenrückblick Aufgaben ({review.get('window_start', '')} .. {review.get('today', '')})",
        "",
        (
            f"- **Bilanz ({review.get('days', 7)}d):** {review.get('done_count', 0)} erledigt · "
            f"{review.get('skipped_count', 0)} übersprungen · {review.get('open_count', 0)} offen "
            f"({review.get('overdue_count', 0)} überfällig, {review.get('undated_count', 0)} undatiert) · "
            f"Quote: **{review.get('completion_rate_pct', 0.0):.0f} %**"
        ),
    ]
    procr = review.get("procrastinated") or []
    if procr:
        lines.append(
            f"- **Prokrastination:** {len(procr)} geschobene/überfällige Aufgabe(n) "
            f"({review.get('stale_count', 0)}x >=7d STALE, Ø {review.get('avg_age_days', 0.0)}d, Max {review.get('max_age_days', 0)}d):"
        )
        for p in procr[:8]:
            badge = " [STALE]" if p.get("stale") else ""
            disp_what = re.sub(r"\s+", " ", _ORIG_DATE_RX.sub("", str(p.get("what") or ""))).strip()
            lines.append(
                f"  - `{p['date']}` {disp_what} *(orig {p['orig_date']}, {p['age_days']}d alt{badge})*"
            )
    else:
        lines.append("- **Prokrastination:** keine geschobenen oder überfälligen Aufgaben.")

    blk_cols = review.get("blocked_collisions") or []
    if blk_cols:
        lines.append(f"- **Kollision mit `[blocked]`-Tagen ({len(blk_cols)}):**")
        for b in blk_cols[:5]:
            lines.append(f"  - `{b['date']}` {b['what']} — verschieben empfohlen (`atlas.py todo move ...`)")

    sync_conf = review.get("sync_conflicts") or []
    if sync_conf:
        lines.append(f"- **Offene Kalender-Sync-Konflikte ({len(sync_conf)}):**")
        for sc in sync_conf[:5]:
            lines.append(f"  - `{sc['id']}` ({sc['kind']}, {sc['date']}): {sc['summary']}")

    slots = review.get("suggested_free_days") or []
    if slots:
        slot_s = ", ".join(f"{s['date']} ({s['weekday']}, Last {s['busy_count']})" for s in slots)
        lines.append(f"- **Freie Slots (7d):** {slot_s}")
    return "\n".join(lines) + "\n"


def suggest_free_days(cal_items, today=None, horizon_days=7, count=2, excluded_layers=None):
    """Zero-token helper: pick up to `count` lightest upcoming days (preferring 1 weekday + 1 weekend day).

    Avoids `[blocked]` days, respects `freebusy: false` items/layers, and ranks remaining days by fewest
    scheduled events, workouts, `[todo]`s, and `[deadline]`s.
    Returns list of dicts: `[{"date": "YYYY-MM-DD", "weekday": "Thu", "busy_count": 0, "is_weekend": False}]`.
    """
    today = today or dt.date.today()
    wd_names = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    excl_norm = set()
    for ex in (excluded_layers or ()):
        s_ex = str(ex or "").strip().replace("\\", "/").lower()
        if s_ex:
            excl_norm.add(s_ex)
            excl_norm.add(os.path.basename(s_ex))
            if s_ex.endswith(".md"):
                excl_norm.add(os.path.basename(s_ex)[:-3])
    candidates = []
    for offset in range(1, max(2, int(horizon_days or 7)) + 1):
        d = today + dt.timedelta(days=offset)
        blocked = False
        busy_score = 0
        for it in (cal_items or []):
            if it.get("status") not in ("open", None, ""):
                continue
            if it.get("freebusy") is False:
                continue
            if excl_norm:
                it_rel = str(it.get("rel") or "").replace("\\", "/").lower()
                it_layer = str(it.get("layer") or it.get("layer_id") or "").lower()
                if (
                    it_rel in excl_norm
                    or os.path.basename(it_rel) in excl_norm
                    or (it_layer and it_layer in excl_norm)
                ):
                    continue
            s_d = it.get("start")
            e_d = it.get("end") or s_d
            if isinstance(s_d, str):
                try:
                    s_d = dt.date.fromisoformat(s_d[:10])
                except ValueError:
                    continue
            if isinstance(e_d, str):
                try:
                    e_d = dt.date.fromisoformat(e_d[:10])
                except ValueError:
                    e_d = s_d
            if not (s_d <= d <= e_d):
                continue
            k = str(it.get("kind") or "")
            if k == "birthday":
                continue
            if k == "blocked":
                blocked = True
                break
            if k in ("event", "workout", "todo", "deadline") and it.get("time"):
                busy_score += 2
            elif k in ("event", "workout", "goal", "todo", "deadline"):
                busy_score += 1
        if blocked:
            continue
        candidates.append({
            "date": d.isoformat(),
            "weekday": wd_names[d.weekday()],
            "busy_count": busy_score,
            "is_weekend": d.weekday() >= 5,
            "offset": offset,
        })
    if not candidates:
        return []
    weekdays = sorted((c for c in candidates if not c["is_weekend"]), key=lambda c: (c["busy_count"], c["offset"]))
    weekends = sorted((c for c in candidates if c["is_weekend"]), key=lambda c: (c["busy_count"], c["offset"]))
    picked = []
    if weekdays:
        picked.append(weekdays[0])
    if weekends and len(picked) < count:
        picked.append(weekends[0])
    if len(picked) < count:
        used = {p["date"] for p in picked}
        for c in sorted(candidates, key=lambda c: (c["busy_count"], c["offset"])):
            if c["date"] not in used:
                picked.append(c)
                used.add(c["date"])
                if len(picked) >= count:
                    break
    return sorted(picked, key=lambda c: c["date"])


def add_todo_in_brain(
    brain,
    text,
    target_date_spec=None,
    prio="med",
    kind="todo",
    time_spec=None,
    today=None,
    layer_file=None,
    target_date=None,
):
    """Add a dated `[kind]` item under `## Timeline` (supports `target_date="auto"`) or an undated `[prio]` task under `## Open To-Dos`."""
    eff_spec = target_date_spec if target_date_spec is not None else target_date
    with brain_write_lock(brain):
        return _add_todo_in_brain_unlocked(
            brain, text, target_date_spec=eff_spec, prio=prio, kind=kind,
            time_spec=time_spec, today=today, layer_file=layer_file,
        )


def _add_todo_in_brain_unlocked(brain, text, target_date_spec=None, prio="med", kind="todo", time_spec=None, today=None, layer_file=None):
    clean = str(text or "").strip()
    if len(clean) < 2:
        return {"ok": False, "error": "task text is empty", "code": 400}
    eff_kind = str(kind or "todo").strip().lower()
    if not re.match(r"^[a-z]+(?::[a-zA-Z0-9_-]+)?$", eff_kind):
        return {"ok": False, "error": f"invalid item kind: {kind!r}", "code": 400}
    t_str = ""
    if time_spec:
        ts = str(time_spec).strip()
        if not re.match(r"^\d{1,2}:\d{2}(?:-\d{1,2}:\d{2})?$", ts):
            return {"ok": False, "error": f"invalid --time {time_spec!r} (expected HH:MM or HH:MM-HH:MM)", "code": 400}
        t_str = f" {ts}"
    target_rel = "calendar/README.md"
    if layer_file and str(layer_file).strip():
        raw_lf = str(layer_file).strip()
        if (
            "/" in raw_lf
            or "\\" in raw_lf
            or ".." in raw_lf
            or ":" in raw_lf
            or raw_lf in (".", "..")
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", raw_lf)
        ):
            return {"ok": False, "error": f"invalid layer file: {layer_file!r}", "code": 400}
        lf = os.path.basename(raw_lf)
        if not lf.lower().endswith(".md"):
            lf += ".md"
        if lf.startswith("."):
            return {"ok": False, "error": f"invalid layer file: {layer_file!r}", "code": 400}
        target_rel = f"calendar/{lf}"
    if target_rel == "calendar/README.md":
        cal_path, lines, had_nl = _ensure_calendar_readme_lines(brain)
    else:
        cal_dir = os.path.join(brain, "calendar")
        os.makedirs(cal_dir, exist_ok=True)
        cal_path = os.path.join(cal_dir, os.path.basename(target_rel))
        cal_dir_real = os.path.realpath(cal_dir)
        cal_path_real = os.path.realpath(cal_path)
        if cal_path_real != cal_dir_real and not cal_path_real.startswith(cal_dir_real + os.sep):
            return {"ok": False, "error": f"invalid layer file escape: {layer_file!r}", "code": 400}
        if not os.path.isfile(cal_path):
            lbl = os.path.splitext(os.path.basename(target_rel))[0]
            base = f"---\nsummary: Calendar layer {lbl}\ntags: [atlas, calendar]\ncal_layer: {lbl}\n---\n# Calendar: {lbl}\n\n## Timeline\n"
            w_err0 = _atomic_write_text(cal_path, base)
            if w_err0:
                return {"ok": False, "error": w_err0, "code": 500}
        with open(cal_path, encoding="utf-8", errors="replace") as fh:
            raw_c = fh.read()
        had_nl = raw_c.endswith("\n") or not raw_c
        lines = raw_c.splitlines()
    if _is_readonly_calendar_md(lines):
        return {"ok": False, "error": f"{target_rel} is a read-only calendar layer (`cal_mode: read-only`) and cannot be modified locally", "code": 403}
    if target_date_spec:
        auto_scheduled = str(target_date_spec).strip().lower() == "auto"
        if auto_scheduled:
            target_iso = pick_auto_todo_date(brain, today=today, priority=prio)
        else:
            try:
                target_iso = parse_target_date(target_date_spec, today=today)
            except ValueError as exc:
                return {"ok": False, "error": str(exc), "code": 400}
        entry = f"- [ ] {target_iso}{t_str} [{eff_kind}] {clean}"
        ln = _insert_into_timeline_lines(lines, entry, target_iso)
        w_err = _atomic_write_text(cal_path, "\n".join(lines) + "\n")
        if w_err:
            return {"ok": False, "error": w_err, "code": 500}
        res_ok = {"ok": True, "rel": target_rel, "line": ln, "date": target_iso, "entry": entry}
        if auto_scheduled:
            res_ok["auto_scheduled"] = True
        return res_ok

    eff_prio = prio.lower() if str(prio or "").lower() in ("high", "med", "low") else "med"
    entry = f"- [ ] [{eff_prio}] {clean}"
    ln = _insert_into_open_todos_lines(lines, entry)
    w_err = _atomic_write_text(cal_path, "\n".join(lines) + "\n")
    if w_err:
        return {"ok": False, "error": w_err, "code": 500}
    return {"ok": True, "rel": target_rel, "line": ln, "prio": eff_prio, "entry": entry}


def _strava_oauth_state_path(brain):
    return os.path.join(brain, "_atlas", "cache", "strava_oauth_states.json")


def mint_strava_oauth_state(brain, port=8765, ttl_seconds=600):
    """Mint single-use CSRF `state` token for Strava loopback OAuth (10 min TTL, `chmod 600`)."""
    eff_port = int(port) if 1024 <= int(port) <= 65535 else 8765
    state = f"atlas-strava:{eff_port}:{secrets.token_urlsafe(20)}"
    p = _strava_oauth_state_path(brain)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    now_ts = int(time.time())
    store = {}
    if os.path.isfile(p):
        try:
            with open(p, encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                store = {
                    str(k): v for k, v in raw.items()
                    if isinstance(v, dict) and now_ts - int(v.get("ts") or 0) < ttl_seconds
                }
        except Exception:
            store = {}
    store[state] = {"ts": now_ts, "port": eff_port}
    if len(store) > 16:
        store = dict(sorted(store.items(), key=lambda kv: int(kv[1].get("ts") or 0))[-16:])
    tmp = f"{p}.{os.getpid()}.{threading.get_ident()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(store).encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, p)
    return state


def consume_strava_oauth_state(brain, state, ttl_seconds=600):
    """Verify & atomically consume a minted Strava OAuth CSRF `state` token."""
    cand = str(state or "").strip()
    if not cand:
        return False
    p = _strava_oauth_state_path(brain)
    if not os.path.isfile(p):
        return False
    now_ts = int(time.time())
    try:
        with open(p, encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            return False
    except Exception:
        return False
    matched = False
    remaining = {}
    for k, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        if now_ts - int(entry.get("ts") or 0) >= ttl_seconds:
            continue
        if secrets.compare_digest(str(k), cand):
            matched = True
        else:
            remaining[str(k)] = entry
    if matched:
        try:
            tmp = f"{p}.{os.getpid()}.{threading.get_ident()}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, json.dumps(remaining).encode("utf-8"))
            finally:
                os.close(fd)
            os.replace(tmp, p)
        except OSError:
            pass
    return matched


# ---------------------------------------------------------------------------
# Headless Loopback OAuth Callback Server (`atlas-oauth-v8`)
# Zero HTML dashboards, zero static file serving — strictly OAuth connect/callback.
# ---------------------------------------------------------------------------

OAUTH_SERVER_SCRIPT = """import html, http.server, os, subprocess, sys, urllib.parse
sys.dont_write_bytecode = True
try:
    sys.stdout = sys.stderr = open(os.devnull, "w")
except OSError:
    pass

PORT = int(sys.argv[1])
CACHE_DIR = os.path.abspath(sys.argv[2])
BRAIN_DIR = os.path.normpath(os.path.join(CACHE_DIR, "..", ".."))
ATLAS_DIR = os.path.join(BRAIN_DIR, "_atlas")
TOOLS_DIR = os.path.abspath(sys.argv[3]) if len(sys.argv) > 3 and os.path.isdir(sys.argv[3]) else os.path.join(ATLAS_DIR, "tools")
ATLAS_PY = os.path.join(TOOLS_DIR, "atlas.py")

if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

def _get_strava_cid():
    p = os.path.join(BRAIN_DIR, "_secrets", "strava.env")
    broker_override = (os.environ.get("ATLAS_STRAVA_BROKER_URL") or "").strip().lower()
    if os.path.isfile(p):
        try:
            with open(p, encoding="utf-8") as fh:
                for line in fh:
                    s = line.strip()
                    if s.startswith("STRAVA_CLIENT_ID="):
                        v = s.split("=", 1)[1].strip().strip("\\"'")
                        if v:
                            return v
                    elif s.startswith("STRAVA_BROKER_URL="):
                        broker_override = s.split("=", 1)[1].strip().strip("\\"'").lower()
        except OSError:
            pass
    env_cid = (os.environ.get("ATLAS_STRAVA_CLIENT_ID") or "").strip()
    if env_cid:
        return env_cid
    if broker_override in ("none", "off", "disabled"):
        return ""
    return "91804"

def _result_page(title, heading, detail, ok=True):
    col = "#34d399" if ok else "#f43f5e"
    return (
        f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{html.escape(title)}</title></head>"
        f"<body style='font-family:Inter,system-ui,sans-serif;background:#070a0f;color:#e2e8f0;display:flex;"
        f"align-items:center;justify-content:center;height:100vh;margin:0'>"
        f"<div style='background:#0d121b;border:1px solid rgba(255,255,255,0.1);padding:32px 40px;"
        f"border-radius:14px;text-align:center;max-width:520px'>"
        f"<h2 style='margin:0 0 12px;color:{col}'>{heading}</h2>"
        f"<p style='color:#94a3b8;font-size:14px;line-height:1.5;margin:0'>{detail}</p>"
        f"</div></body></html>"
    ).encode("utf-8")

class _OAuthHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args, **kwargs):
        pass

    def _send_bytes(self, status, body, content_type="text/html; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        srv_port = self.server.server_address[1]

        if parsed.path == "/healthz":
            self._send_bytes(200, b"atlas-oauth-v8", "text/plain; charset=utf-8")
            return

        if parsed.path == "/strava-connect":
            cid = _get_strava_cid()
            if not cid:
                detail = (
                    "Configure your Strava API application once via CLI:<br>"
                    "<code style='color:#38bdf8'>atlas.py coach auth-strava --client-id &lt;ID&gt; --client-secret &lt;SECRET&gt;</code>"
                )
                self._send_bytes(200, _result_page("Atlas · Strava Setup", "Strava API Setup", detail, ok=True))
                return
            from atlas_lib import cal_engine as _ce
            state = _ce.mint_strava_oauth_state(BRAIN_DIR, port=srv_port)
            redir = urllib.parse.quote(f"http://127.0.0.1:{srv_port}/strava-callback", safe="")
            st_q = urllib.parse.quote(state, safe="")
            url = (f"https://www.strava.com/oauth/authorize?client_id={urllib.parse.quote(cid, safe='')}&response_type=code"
                   f"&redirect_uri={redir}&approval_prompt=force&scope=read,activity:read,activity:read_all,profile:read_all&state={st_q}")
            self._redirect(url)
            return

        if parsed.path in ("/strava-callback", "/callback"):
            qs = urllib.parse.parse_qs(parsed.query)
            code = (qs.get("code") or [None])[0]
            state = (qs.get("state") or [None])[0]
            from atlas_lib import cal_engine as _ce
            state_ok = _ce.consume_strava_oauth_state(BRAIN_DIR, state)
            ok = False
            if code and state_ok and os.path.isfile(ATLAS_PY):
                res = subprocess.run([sys.executable, "-I", "-B", ATLAS_PY, "--root", os.path.dirname(BRAIN_DIR),
                                      "coach", "auth-strava", "--code", code, "--execute"],
                                     capture_output=True, text=True, timeout=90)
                ok = res.returncode == 0
            msg = "&#10003; Strava connected &amp; synced" if ok else "Strava connection failed or cancelled"
            detail = "You can close this tab and return to your Atlas chat."
            self._send_bytes(200 if ok else 400, _result_page("Atlas · Strava Connect", msg, detail, ok=ok))
            return

        if parsed.path == "/hammerhead-connect":
            from atlas_lib import coach_connectors
            local_cb = f"http://127.0.0.1:{srv_port}/hammerhead-callback"
            cfg = coach_connectors.hammerhead_oauth_config(BRAIN_DIR, local_redirect_uri=local_cb)
            state = coach_connectors.mint_hammerhead_oauth_state(BRAIN_DIR, port=srv_port)
            url = coach_connectors.build_hammerhead_authorize_url(cfg["client_id"], cfg["redirect_uri"], state=state)
            self._redirect(url)
            return

        if parsed.path == "/hammerhead-callback":
            qs = urllib.parse.parse_qs(parsed.query)
            code = (qs.get("code") or [None])[0]
            state = (qs.get("state") or [None])[0]
            from atlas_lib import coach_connectors
            state_ok = coach_connectors.verify_hammerhead_oauth_state(BRAIN_DIR, state)
            ok = False
            if code and state_ok and os.path.isfile(ATLAS_PY):
                res = subprocess.run([sys.executable, "-I", "-B", ATLAS_PY, "--root", os.path.dirname(BRAIN_DIR),
                                      "coach", "auth-hammerhead", "--code", code, "--execute"],
                                     capture_output=True, text=True, timeout=45)
                ok = res.returncode == 0
            msg = "&#10003; Hammerhead Karoo connected" if ok else "Hammerhead connection failed or cancelled"
            detail = "You can close this tab and return to your Atlas chat."
            self._send_bytes(200 if ok else 400, _result_page("Atlas · Hammerhead Connect", msg, detail, ok=ok))
            return

        if parsed.path == "/google-health-connect":
            from atlas_lib import coach_connectors
            local_cb = f"http://127.0.0.1:{srv_port}/google-health-callback"
            cfg = coach_connectors.google_health_oauth_config(BRAIN_DIR, local_redirect_uri=local_cb)
            if not cfg.get("configured"):
                detail = (
                    "Import your Google Cloud OAuth Desktop-App JSON once via CLI:<br>"
                    "<code style='color:#38bdf8'>atlas.py coach auth-google-health --client-json ~/Downloads/client_secret_*.json</code>"
                )
                self._send_bytes(200, _result_page("Atlas · Google Health Setup", "Google Health API v4 Setup", detail, ok=True))
                return
            state, _ver, challenge = coach_connectors.mint_google_health_oauth_state(BRAIN_DIR, port=srv_port)
            url = coach_connectors.build_google_health_authorize_url(
                cfg["client_id"], cfg["redirect_uri"], state=state, code_challenge=challenge, login_hint=cfg.get("login_hint", "")
            )
            self._redirect(url)
            return

        if parsed.path == "/google-health-callback":
            qs = urllib.parse.parse_qs(parsed.query)
            code = (qs.get("code") or [None])[0]
            state = (qs.get("state") or [None])[0]
            local_cb = f"http://127.0.0.1:{srv_port}/google-health-callback"
            from atlas_lib import coach_connectors
            state_ok, verifier = coach_connectors.consume_google_health_oauth_state(BRAIN_DIR, state)
            ok = False
            if code and state_ok and os.path.isfile(ATLAS_PY):
                cmd_gh = [
                    sys.executable, "-I", "-B", ATLAS_PY, "--root", os.path.dirname(BRAIN_DIR),
                    "coach", "auth-google-health", "--code", code, "--redirect-uri", local_cb, "--execute",
                ]
                if verifier:
                    cmd_gh += ["--verifier", verifier]
                res = subprocess.run(cmd_gh, capture_output=True, text=True, timeout=90)
                ok = res.returncode == 0
            msg = "&#10003; Google Health connected &amp; synced" if ok else "Google Health connection failed or cancelled"
            detail = "You can close this tab and return to your Atlas chat."
            self._send_bytes(200 if ok else 400, _result_page("Atlas · Google Health Connect", msg, detail, ok=ok))
            return

        if parsed.path == "/gcal-connect":
            qs = urllib.parse.parse_qs(parsed.query)
            acct = (qs.get("account") or ["personal"])[0].strip() or "personal"
            from atlas_lib import gcal_provider as _gp
            local_cb = f"http://127.0.0.1:{srv_port}/gcal-callback"
            cfg = _gp.gcal_oauth_config(BRAIN_DIR, account_id=acct, local_redirect_uri=local_cb)
            if not cfg.get("configured"):
                detail = (
                    "Import your Google Cloud OAuth Desktop-App JSON once via CLI:<br>"
                    f"<code style='color:#38bdf8'>atlas.py cal auth --account {html.escape(acct)} --client-json ~/Downloads/client_secret_*.json</code>"
                )
                self._send_bytes(200, _result_page("Atlas · Google Calendar Setup", "Google Calendar Sync Setup", detail, ok=True))
                return
            state, _ver, challenge = _gp.mint_gcal_oauth_state(BRAIN_DIR, account_id=acct, port=srv_port)
            url = _gp.build_gcal_authorize_url(
                cfg["client_id"], cfg["redirect_uri"], state=state, code_challenge=challenge, login_hint=cfg.get("login_hint", "")
            )
            self._redirect(url)
            return

        if parsed.path == "/gcal-callback":
            qs = urllib.parse.parse_qs(parsed.query)
            code = (qs.get("code") or [None])[0]
            state = (qs.get("state") or [None])[0]
            local_cb = f"http://127.0.0.1:{srv_port}/gcal-callback"
            from atlas_lib import gcal_provider as _gp
            state_ok, acct_id, verifier = _gp.consume_gcal_oauth_state(BRAIN_DIR, state)
            ok = False
            if code and state_ok and os.path.isfile(ATLAS_PY):
                cmd_gc = [
                    sys.executable, "-I", "-B", ATLAS_PY, "--root", os.path.dirname(BRAIN_DIR),
                    "cal", "auth", "--account", acct_id or "personal", "--code", code,
                    "--redirect-uri", local_cb, "--execute",
                ]
                if verifier:
                    cmd_gc += ["--verifier", verifier]
                res = subprocess.run(cmd_gc, capture_output=True, text=True, timeout=60)
                ok = res.returncode == 0
            safe_acct = html.escape(acct_id or "personal")
            msg = f"&#10003; Google Calendar ({safe_acct}) connected" if ok else "Google Calendar connection failed or cancelled"
            detail = "You can close this tab and return to your Atlas chat."
            self._send_bytes(200 if ok else 400, _result_page("Atlas · Google Calendar Connect", msg, detail, ok=ok))
            return

        self._send_bytes(404, b"Atlas OAuth loopback helper - use Atlas in chat.\\n", "text/plain; charset=utf-8")

srv = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), _OAuthHandler)
port_file = os.path.join(CACHE_DIR, "cal_port.txt")
pid_file = os.path.join(CACHE_DIR, "oauth_server.pid")
try:
    with open(port_file, "w", encoding="utf-8") as _pf:
        _pf.write(str(srv.server_address[1]))
except OSError:
    pass
try:
    with open(pid_file, "w", encoding="utf-8") as _pidf:
        _pidf.write(str(os.getpid()))
except OSError:
    pass
srv.serve_forever()
"""

# Backward-compatible name alias
CAL_SERVER_SCRIPT = OAUTH_SERVER_SCRIPT


def _stop_instance_oauth_server(cache_dir):
    """Stop only this Atlas instance's previous OAuth loopback server using its PID file."""
    pid_file = os.path.join(cache_dir, "oauth_server.pid")
    if not os.path.isfile(pid_file):
        return
    try:
        with open(pid_file, encoding="utf-8") as fh:
            old_pid = int(fh.read().strip())
    except (OSError, ValueError):
        old_pid = 0
    if old_pid > 0 and old_pid != os.getpid():
        try:
            if os.name == "nt":
                kill_ps = (
                    f"Get-CimInstance Win32_Process -Filter \"ProcessId = {old_pid} AND "
                    "(CommandLine LIKE '%_cal_server.py%' OR CommandLine LIKE '%_oauth_server.py%')\" "
                    "| Invoke-CimMethod -MethodName Terminate | Out-Null"
                )
                subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", kill_ps],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=4,
                    creationflags=0x08000000,
                )
                time.sleep(0.1)
            else:
                is_ours = True
                cmdline_p = f"/proc/{old_pid}/cmdline"
                if os.path.isfile(cmdline_p):
                    try:
                        with open(cmdline_p, "rb") as cfh:
                            raw_cmd = cfh.read().decode("utf-8", errors="ignore")
                        is_ours = ("_oauth_server.py" in raw_cmd or "_cal_server.py" in raw_cmd)
                    except OSError:
                        is_ours = False
                if is_ours:
                    os.kill(old_pid, signal.SIGTERM)
                    time.sleep(0.1)
        except Exception:
            pass
    try:
        os.remove(pid_file)
    except OSError:
        pass


def oauth_http_ok(port):
    """Verify the headless OAuth loopback helper returns HTTP 200 on `/healthz` with `atlas-oauth-v8`."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=0.25) as resp:
            return resp.status == 200 and OAUTH_SERVER_HEALTH_TOKEN in resp.read()
    except Exception:
        return False


cal_http_ok = oauth_http_ok


def write_oauth_server_script(cache_dir):
    """Materialize `_oauth_server.py` inside `cache_dir` and return its absolute path."""
    os.makedirs(cache_dir, exist_ok=True)
    srv_script = os.path.join(cache_dir, "_oauth_server.py")
    with open(srv_script, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(OAUTH_SERVER_SCRIPT)
    return srv_script


write_server_script = write_oauth_server_script


def ensure_oauth_server(cache_dir, start_server=False, probe=False, tools_dir=None, hook_py=None):
    """Ensure the minimal headless loopback OAuth helper runs on `http://127.0.0.1:<port>` and return its base URL."""
    port_file = os.path.join(cache_dir, "cal_port.txt")
    port = 8765
    try:
        with open(port_file, encoding="utf-8") as fh:
            port = int(fh.read().strip())
    except (OSError, ValueError):
        pass
    if not start_server or probe or os.environ.get("ATLAS_NO_CAL_SERVER"):
        return f"http://127.0.0.1:{port}"
    if oauth_http_ok(port):
        return f"http://127.0.0.1:{port}"
    _stop_instance_oauth_server(cache_dir)
    for cand in range(8765, 8795):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", cand))
                port = cand
                break
        except OSError:
            continue
    try:
        srv_script = write_oauth_server_script(cache_dir)
        with open(port_file, "w", encoding="utf-8") as fh:
            fh.write(str(port))
        py_exe = sys.executable
        if os.name == "nt":
            pyw = os.path.join(os.path.dirname(py_exe), "pythonw.exe")
            if os.path.isfile(pyw):
                py_exe = pyw
        here = os.path.dirname(os.path.abspath(__file__))
        eff_tools = tools_dir or os.path.normpath(os.path.join(here, ".."))
        server_cmd = [py_exe, "-I", "-B", srv_script, str(port), cache_dir, eff_tools]
        if os.name == "nt":
            cmdline = subprocess.list2cmdline(server_cmd).replace("'", "''")
            wdir = cache_dir.replace("'", "''")
            ps = (
                f"$si = New-CimInstance -ClientOnly -ClassName Win32_ProcessStartup -Property @{{ShowWindow=[uint16]0}}; "
                f"Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
                f"-Arguments @{{CommandLine='{cmdline}'; CurrentDirectory='{wdir}'; ProcessStartupInformation=$si}} | Out-Null"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=0x08000000,
            )
        else:
            subprocess.Popen(
                server_cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
        for _ in range(20):
            if oauth_http_ok(port):
                break
            time.sleep(0.1)
    except Exception:
        pass
    return f"http://127.0.0.1:{port}"


ensure_calendar_server = ensure_oauth_server
