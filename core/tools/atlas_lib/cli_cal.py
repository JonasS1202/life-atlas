"""Atlas calendar, deadlines, ICS sync, multi-provider cal & to-do CLI commands (Python 3 stdlib only)."""
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys

from atlas_lib import cal_engine, cal_sync, caldav_provider, gcal_provider
from atlas_lib.cli_core import fwd, hook_module, paths, read, say, write

# ================================================================= deadlines

def _deadlines(brain, days):
    hk = hook_module(brain)
    out = []
    for when, delta, what, rel in hk.deadlines(hk.load_index(), days=10 ** 6 if days is None else days):
        out.append((when.isoformat(), delta, what, rel))
    return out


def cmd_deadlines(args):
    _root, brain = paths(args)
    items = _deadlines(brain, None if args.all else args.days)
    for when, delta, what, rel in items:
        say(f"{when}  ({'overdue ' + str(-delta) + ' d' if delta < 0 else 'in ' + str(delta) + ' d'})  {what}  [{rel}]")
    if args.ics:
        _write_ics(args.ics, items)


def _ics_escape(text):
    """RFC-5545 TEXT escaping (`\\`, newline, `,`, `;`)."""
    s = str(text or "").replace("\\", "\\\\").replace("\r\n", "\n").replace("\r", "\n")
    return s.replace("\n", "\\n").replace(",", "\\,").replace(";", "\\;")


def _write_ics(ics_path, items):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//life-atlas//calendar//EN", "CALSCALE:GREGORIAN"]
    for when, _d, what, rel in items:
        day = when.replace("-", "")
        nxt = (dt.date.fromisoformat(when) + dt.timedelta(days=1)).strftime("%Y%m%d")
        uid = hashlib.sha1(f"{when}|{what}|{rel}".encode("utf-8")).hexdigest()
        summary = _ics_escape(what or rel)
        desc = _ics_escape(f"Atlas page: {rel}")
        lines += ["BEGIN:VEVENT", f"UID:{uid}@life-atlas",
                  f"DTSTAMP:{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%SZ}",
                  f"DTSTART;VALUE=DATE:{day}", f"DTEND;VALUE=DATE:{nxt}", f"SUMMARY:{summary}",
                  f"DESCRIPTION:{desc}", "BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{summary}",
                  "TRIGGER:-P3D", "END:VALARM", "END:VEVENT"]
    lines.append("END:VCALENDAR")
    with open(ics_path, "w", encoding="utf-8", newline="\r\n") as fh:
        fh.write("\n".join(lines) + "\n")
    say(f"Wrote {len(items)} event(s) to {ics_path}")


def _parse_ics_text(text, today, horizon_days=90):
    """Parse VEVENT blocks from an .ics string (stdlib only) into timeline lines."""
    out = []
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S):
        unfolded = re.sub(r"\r?\n[ \t]", "", block)
        dtstart = re.search(r"(?m)^DTSTART(?:;[^:]*)?:(\d{8})(?:T(\d{2})(\d{2}))?", unfolded)
        dtend = re.search(r"(?m)^DTEND(?:;[^:]*)?:(\d{8})(?:T(\d{2})(\d{2}))?", unfolded)
        summ = re.search(r"(?m)^SUMMARY(?:;[^:]*)?:(.+)$", unfolded)
        if not dtstart or not summ:
            continue
        try:
            s_date = dt.date.fromisoformat(f"{dtstart.group(1)[:4]}-{dtstart.group(1)[4:6]}-{dtstart.group(1)[6:8]}")
        except ValueError:
            continue
        e_date = s_date
        if dtend:
            try:
                ed = dt.date.fromisoformat(f"{dtend.group(1)[:4]}-{dtend.group(1)[4:6]}-{dtend.group(1)[6:8]}")
                if not dtend.group(2) and ed > s_date:
                    ed -= dt.timedelta(days=1)
                if ed >= s_date:
                    e_date = ed
            except ValueError:
                pass
        delta = 0 if s_date <= today <= e_date else ((s_date - today).days if s_date > today else (e_date - today).days)
        if not (0 <= delta <= horizon_days):
            continue
        t_part = ""
        if dtstart.group(2):
            t_part = f"{dtstart.group(2)}:{dtstart.group(3)} "
            if dtend and dtend.group(2) and s_date == e_date:
                t_part = f"{dtstart.group(2)}:{dtstart.group(3)}-{dtend.group(2)}:{dtend.group(3)} "
        d_part = s_date.isoformat() if s_date == e_date else f"{s_date.isoformat()}..{e_date.isoformat()}"
        title = summ.group(1).strip().replace("\\,", ",").replace("\\;", ";")
        kind = "blocked" if s_date != e_date else "event"
        out.append((s_date, f"- [ ] {d_part} {t_part}[{kind}] {title}"))
    return [line for _d, line in sorted(out)]


def _calendar_init(root, brain, hk, execute):
    """Initialzündung: ensure calendar/README.md + INDEX.md link exist and harvest dates, birthdays & open to-dos."""
    cal_readme = os.path.join(brain, "calendar", "README.md")
    idx_file = os.path.join(brain, "INDEX.md")
    from atlas_lib import cli_update as _cu
    values = _cu._router_values(brain, root)
    created_cal = False
    if not os.path.isfile(cal_readme):
        created_cal = True
        tpl = (
            "---\n"
            "summary: Central calendar and to-do hub: timeline (events, blocked dates, goals, workouts, deadlines, birthdays) and open to-dos\n"
            "tags: [atlas, calendar]\n"
            "---\n"
            "# Calendar & To-Dos\n\n"
            f"Stand: {values['DATE']}. The Atlas-First calendar and task hub for {values['USER_NAME']}.\n\n"
            "## Timeline\n\n"
            "## Open To-Dos\n"
        )
        if execute:
            write(cal_readme, tpl)
    else:
        tpl = read(cal_readme)
    linked_index = False
    if os.path.isfile(idx_file):
        idx_text = read(idx_file)
        if "calendar/README.md" not in idx_text:
            linked_index = True
            if execute:
                if "| `self/` |" in idx_text:
                    idx_text = idx_text.replace(
                        "| `self/` |",
                        "| `calendar/` | Central calendar timeline (events, blocked dates, goals, workouts, birthdays) & open to-dos | `calendar/README.md` |\n| `self/` |",
                        1,
                    )
                else:
                    idx_text = idx_text.rstrip() + "\n- Calendar & To-Dos: `calendar/README.md`\n"
                write(idx_file, idx_text)
    idx = hk.load_index()
    existing_cal = tpl.lower()
    existing_due = {raw.lower() for e in idx.values() for raw in e.get("due", [])}
    harvest_timeline, harvest_todos = [], []
    bday_rx = re.compile(r"(?i)\b(?:geburtstag|geburtsdatum|birthday|geboren|geb\.|born)\b[^0-9\n]{0,25}(\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4})")
    task_rx = re.compile(r"^\s*-\s*\[\s\]\s+(.+)$")
    for dp, dns, fns in os.walk(brain):
        dns[:] = [d for d in dns if d not in (".git", "_secrets", "_archive", "_atlas", "calendar", "journal", "inbox")
                  and not d.startswith(".")]
        for fn in sorted(fns):
            if not fn.lower().endswith(".md"):
                continue
            full = os.path.join(dp, fn)
            rel = fwd(os.path.relpath(full, brain))
            if rel in ("ROUTER.md", "INDEX.md", "settings.md", "tags.md", "glossary.md"):
                continue
            text = read(full)
            title = idx.get(rel, {}).get("title") or os.path.splitext(fn)[0]
            if rel.startswith(("people/", "self/")):
                for m in bday_rx.finditer(text):
                    raw_d = m.group(1)
                    if "." in raw_d:
                        dd, mm, yyyy = raw_d.split(".")
                        iso = f"{int(yyyy):04d}-{int(mm):02d}-{int(dd):02d}"
                    else:
                        iso = raw_d
                    mm_dd = iso[4:]
                    entry = f"- [ ] {iso} [birthday] {title}"
                    if iso.lower() not in existing_cal and not any(iso in d or mm_dd in d for d in existing_due):
                        harvest_timeline.append(entry)
                        existing_cal += "\n" + entry.lower()
            is_checklist_file = any(w in fn.lower() for w in ("todo", "checkliste", "aufgaben"))
            in_open_sec = False
            for line in text.splitlines():
                if line.startswith("#"):
                    low_h = line.lower()
                    in_open_sec = any(w in low_h for w in ("offene punkte", "offene to-dos", "open to-dos",
                                                           "noch offen", "checkliste", "backlog"))
                    if "erledigt" in low_h and "offen" not in low_h:
                        in_open_sec = False
                    continue
                tm = task_rx.match(line)
                if tm:
                    task_text = tm.group(1).strip()
                    if len(task_text) < 4 or task_text.startswith("("):
                        continue
                    if task_text.lower() in existing_cal:
                        continue
                    dm = re.match(r"^(\d{4}-\d{2}-\d{2})\b\s*[-:–—]?\s*(.+)$", task_text)
                    if dm:
                        entry = f"- [ ] {dm.group(1)} [todo] {dm.group(2).strip()} ({rel})"
                        harvest_timeline.append(entry)
                    else:
                        entry = f"- [ ] [med] {task_text} ({rel})"
                        harvest_todos.append(entry)
                    existing_cal += "\n" + task_text.lower()
                    continue
                if is_checklist_file and in_open_sec:
                    nm = re.match(r"^\d+\.\s+\*\*(.+?)\*\*(.*)$", line.strip())
                    if nm:
                        headline = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", (nm.group(1) + " " + nm.group(2))).replace("**", "").replace("`", "").strip()
                        headline = re.sub(r"\s*:\s*$", "", headline).strip()
                        if re.search(r"\b(erledigt|abgeschlossen|done)\b", headline, re.I) or headline.lower() in existing_cal:
                            continue
                        prio = "high" if re.search(r"\b(urgent|dringend|wichtig|nachziehen|nachtragen|frist)\b", headline, re.I) else "med"
                        harvest_todos.append(f"- [ ] [{prio}] {headline} ({rel})")
                        existing_cal += "\n" + headline.lower()
    if execute and (harvest_timeline or harvest_todos):
        cur = read(cal_readme)
        if harvest_timeline:
            if "\n## Timeline" in cur:
                cur = cur.replace("\n## Timeline", "\n## Timeline\n\n" + "\n".join(harvest_timeline), 1)
            else:
                cur = cur.rstrip() + "\n\n## Timeline\n\n" + "\n".join(harvest_timeline) + "\n"
        if harvest_todos:
            if "\n## Open To-Dos" in cur:
                cur = cur.replace("\n## Open To-Dos", "\n## Open To-Dos\n\n" + "\n".join(harvest_todos), 1)
            else:
                cur = cur.rstrip() + "\n\n## Open To-Dos\n\n" + "\n".join(harvest_todos) + "\n"
        write(cal_readme, cur)
    due_count = sum(len(e.get("due", [])) for e in idx.values())
    say(f"calendar init ({'applied' if execute else 'dry-run'}): "
        f"calendar/README.md {'created' if created_cal else 'exists'}, "
        f"INDEX.md {'linked' if linked_index else 'ok'}, "
        f"{due_count} decentralized due: item(s), "
        f"{len(harvest_timeline)} timeline item(s) and {len(harvest_todos)} open to-do(s) harvested from brain.")


def _print_calendar_sync_footer(brain):
    """Print a 1-line external calendar sync summary in chat-first CLI output."""
    try:
        cs = cal_sync.get_sync_ui_summary(brain)
        if cs.get("enabled"):
            n_layers = len(cs.get("layers") or [])
            confs = int(cs.get("open_conflicts") or 0)
            c_bit = f", {confs} open conflict(s)" if confs else ""
            say(f"Sync: external calendar sync active ({n_layers} layer(s){c_bit}) — `atlas.py cal status|freebusy|sync`.")
    except Exception:
        pass


def cmd_calendar(args):
    root, brain = paths(args)
    hk = hook_module(brain)
    if args.init:
        _calendar_init(root, brain, hk, args.execute)
        return
    today = dt.date.today()
    if args.sync_ics:
        src = args.ics_source or hk.settings().get("calendar_ics", "").strip()
        if not src:
            sys.exit("No .ics source: pass --ics-source <url_or_path> or set `calendar_ics:` in brain/settings.md.")
        if re.match(r"^https?://", src):
            import urllib.request
            with urllib.request.urlopen(src, timeout=15) as resp:
                ics_text = resp.read().decode("utf-8", errors="replace")
        else:
            ics_text = read(os.path.expanduser(src))
        lines = []
        try:
            t_min = dt.datetime.combine(today, dt.time.min, tzinfo=dt.timezone.utc)
            t_max = dt.datetime.combine(today + dt.timedelta(days=90), dt.time.max, tzinfo=dt.timezone.utc)
            evs = caldav_provider.expand_ics_to_provider_events(
                ics_text, "sync-ics", "", t_min, t_max, single_events=True
            )
            parsed_rows = []
            for ev in evs:
                if str(ev.get("status") or "").lower() == "cancelled":
                    continue
                pe = cal_sync.parse_gcal_event(ev, default_kind="event")
                if not pe or not pe.get("start"):
                    continue
                try:
                    sd = dt.date.fromisoformat(pe["start"])
                    ed = dt.date.fromisoformat(pe.get("end") or pe["start"])
                except ValueError:
                    continue
                delta = 0 if sd <= today <= ed else ((sd - today).days if sd > today else (ed - today).days)
                if not (0 <= delta <= 90):
                    continue
                d_part = sd.isoformat() if sd == ed else f"{sd.isoformat()}..{ed.isoformat()}"
                t_part = f"{pe['time']} " if pe.get("time") else ""
                kind = "blocked" if sd != ed else "event"
                parsed_rows.append((sd, f"- [ ] {d_part} {t_part}[{kind}] {pe['what']}"))
            lines = [ln for _d, ln in sorted(parsed_rows)]
        except Exception:
            lines = []
        if not lines:
            lines = _parse_ics_text(ics_text, today)
        cal_readme = os.path.join(brain, "calendar", "README.md")
        cur = read(cal_readme) if os.path.isfile(cal_readme) else ""
        added = [ln for ln in lines if ln.lower() not in cur.lower()]
        say(f"sync-ics: {len(lines)} upcoming event(s) in feed, {len(added)} new.")
        for ln in added[:25]:
            say(f"  {ln}")
        if args.execute and added and os.path.isfile(cal_readme):
            with cal_engine.brain_write_lock(brain):
                cur = read(cal_readme)
                added = [ln for ln in lines if ln.lower() not in cur.lower()]
                if added:
                    if "\n## Timeline" in cur:
                        cur = cur.replace("\n## Timeline", "\n## Timeline\n\n" + "\n".join(added), 1)
                    else:
                        cur = cur.rstrip() + "\n\n## Timeline\n\n" + "\n".join(added) + "\n"
                    write(cal_readme, cur)
            say("Applied to brain/calendar/README.md.")
        return
    if getattr(args, "sync", False):
        sres = cal_sync.run_sync(brain, execute=True)
        if not sres.get("ok"):
            say(f"cal sync skipped: {sres.get('error')}")
        else:
            say(
                f"cal sync: +{sres['pulled_new']}/~{sres['pulled_updated']}/-{sres['pulled_cancelled']} pulled, "
                f"+{sres['pushed_new']}/~{sres['pushed_updated']}/-{sres['pushed_deleted']} pushed, "
                f"{sres['auto_linked']} linked, {sres['open_conflicts']} conflict(s)."
            )
    idx = hk.load_index()
    if getattr(args, "for_role", None) == "coach":
        all_items = hk.calendar_items(idx, days=365, past_days=14, include_done=True)
        goals = [i for i in all_items if i["kind"] == "goal" and i["delta"] >= 0 and i["status"] == "open"]
        blocked = [i for i in all_items if 0 <= i["delta"] <= 28 and i["status"] == "open"
                   and (i["kind"] == "blocked" or (i["kind"] == "event" and i["delta"] <= 7 and i["time"]))]
        workouts = [i for i in all_items if -14 <= i["delta"] <= 14 and i["kind"] == "workout"]
        coach_ctx = hk._extract_coach_context(idx) if hasattr(hk, "_extract_coach_context") else {}
        if coach_ctx.get("metrics"):
            say("=== ATHLETE PROFILE (from brain) ===")
            for m in coach_ctx["metrics"]:
                say(f"  {m['label']}: {m['value']}")
        say("=== GOALS & RACES (next 365 d) ===")
        for g in goals:
            k = f"goal:{g['subkind']}" if g["subkind"] else "goal"
            say(f"  {g['start'].isoformat()} (in {g['delta']} d / {g['delta'] / 7:.1f} w) [{k}] {g['what']}")
        for mg in coach_ctx.get("macro_goals", []):
            say(f"  [{mg.get('cat', 'macro')}] {mg['title']}: {mg['detail']}")
        if not goals and not coach_ctx.get("macro_goals"):
            say("  (none)")
        say("=== BLOCKED & BUSY WINDOWS (next 28 d) ===")
        for b in blocked:
            span = b["start"].isoformat() if b["start"] == b["end"] else f"{b['start'].isoformat()}..{b['end'].isoformat()}"
            t = f" {b['time']}" if b["time"] else ""
            say(f"  {span}{t} [{b['kind']}] {b['what']}")
        if not blocked:
            say("  (none)")
        say("=== WORKOUTS (last 14 d .. next 14 d) ===")
        box_map = {"open": "[ ]", "done": "[x]", "skipped": "[-]"}
        for w in workouts:
            k = f"workout:{w['subkind']}" if w["subkind"] else "workout"
            say(f"  {box_map.get(w['status'], '[ ]')} {w['start'].isoformat()} [{k}] {w['what']}")
        if not workouts:
            say("  (none)")
        return
    horizon = 10 ** 6 if args.all else args.days
    items = hk.calendar_items(idx, days=horizon, past_days=365 if args.include_done else 3650,
                              include_done=args.include_done)
    box_map = {"open": "[ ]", "done": "[x]", "skipped": "[-]"}
    shown = 0
    for it in items:
        if not args.include_done and it["delta"] < 0 and it["kind"] not in ("todo", "deadline"):
            continue
        span = it["start"].isoformat() if it["start"] == it["end"] else f"{it['start'].isoformat()}..{it['end'].isoformat()}"
        tag = f"overdue {-it['delta']} d" if it["delta"] < 0 else ("today" if it["delta"] == 0 else f"in {it['delta']} d")
        k = f"{it['kind']}:{it['subkind']}" if it["subkind"] else it["kind"]
        t = f"{it['time']} " if it["time"] else ""
        say(f"{box_map.get(it['status'], '[ ]')} {span}  ({tag})  {t}[{k}] {it['what']}  [{it['rel']}]")
        shown += 1
    todos = hk.open_todos(include_done=args.include_done)
    if todos:
        say("Open To-Dos (undated):")
        for td in todos:
            say(f"  {box_map.get(td['status'], '[ ]')} [{td['prio']}] {td['what']}  [{td['rel']}]")
    if shown == 0 and not todos:
        say("calendar: no upcoming items or open to-dos")
    if args.ics:
        _write_ics(args.ics, _deadlines(brain, None if args.all else args.days))
    _print_calendar_sync_footer(brain)


def _resolve_todo_target(hk, idx, query, file_rel=None, line_no=None):
    """Resolve `query` (1-based number `#1`/`1` or text substring) and/or `--file`/`--line` to `(rel, line, what)`."""
    clean_q = (query or "").strip()
    if file_rel:
        return file_rel, line_no, clean_q
    tasks = hk.actionable_tasks(idx, include_upcoming_days=365)
    m_num = re.match(r"^#?(\d+)$", clean_q)
    if m_num:
        n = int(m_num.group(1))
        if 1 <= n <= len(tasks):
            t = tasks[n - 1]
            return t["rel"], (t["line"] if t["line"] > 0 else 0), t["what"]
        sys.exit(f"todo: task #{n} out of range (1..{len(tasks)} active task(s)).")
    if not clean_q:
        sys.exit("todo: specify a task number (e.g. `1`), task text, or `--file <rel> --line <N>`.")
    want = cal_engine._norm_todo_compare(clean_q)
    def _earliest_open(matches):
        return min(matches, key=lambda t: (0 if t.get("date") else 1, t.get("date") or "9999-99-99", t.get("num", 0)))

    exact = [t for t in tasks if cal_engine._norm_todo_compare(t["what"]) == want]
    if exact:
        t = _earliest_open(exact)
        return t["rel"], (t["line"] if t["line"] > 0 else 0), t["what"]
    subs = [t for t in tasks if want in cal_engine._norm_todo_compare(t["what"]) or cal_engine._norm_todo_compare(t["what"]) in want]
    if len(subs) == 1:
        t = subs[0]
        return t["rel"], (t["line"] if t["line"] > 0 else 0), t["what"]
    if len(subs) > 1:
        distinct_titles = {cal_engine._norm_todo_compare(t["what"]) for t in subs}
        if len(distinct_titles) == 1:
            t = _earliest_open(subs)
            return t["rel"], (t["line"] if t["line"] > 0 else 0), t["what"]
        preview = "; ".join(f"#{t['num']} {t['what']} [{t['rel']}]" for t in subs[:5])
        sys.exit(f"todo: ambiguous match '{clean_q}' ({len(subs)} hits: {preview}). Pass task `#num` or `--file`/`--line`.")
    return "calendar/README.md", line_no, clean_q


def cmd_cal(args):
    """Multi-provider (Google Calendar + Apple iCloud / CalDAV) 3-way sync, FreeBusy, invites & RSVP CLI."""
    _root, brain = paths(args)
    hk = hook_module(brain)
    action = (getattr(args, "action", None) or "status").lower()
    as_json = bool(getattr(args, "json", False))

    if action == "auth":
        raw_prov = (getattr(args, "provider", None) or "").strip().lower()
        has_dav_flags = any(
            getattr(args, k, None)
            for k in ("url", "username", "password", "password_stdin", "verify", "init_env")
        )
        is_caldav = (
            raw_prov in ("icloud", "apple", "caldav", "nextcloud", "owncloud", "fastmail", "mailbox", "posteo", "gmx", "webde")
            or (not raw_prov and has_dav_flags)
        )
        if is_caldav:
            preset = raw_prov or ("caldav" if getattr(args, "url", None) else "icloud")
            if preset == "apple":
                preset = "icloud"
            default_acct = preset if preset != "caldav" else "caldav"
            acct = gcal_provider.sanitize_account_id(getattr(args, "account", None) or default_acct)
            url_arg = (getattr(args, "url", None) or "").strip()
            user_arg = (getattr(args, "username", None) or "").strip()
            pw_arg = (getattr(args, "password", None) or "").strip()
            if getattr(args, "password_stdin", False):
                pw_arg = sys.stdin.read().strip()
            elif not pw_arg and user_arg:
                pw_arg = (os.environ.get("ATLAS_CALDAV_PASSWORD") or "").strip()

            p_info = caldav_provider.CALDAV_PRESETS.get(preset, caldav_provider.CALDAV_PRESETS["caldav"])
            if getattr(args, "init_env", False) or (not getattr(args, "verify", False) and not (user_arg and pw_arg)):
                tpl_path = caldav_provider.init_caldav_env_template(
                    brain, account_id=acct, preset=preset, url=url_arg, username=user_arg
                )
                say(f"{p_info['label']} (CalDAV) setup for account '{acct}':")
                say(f"  {p_info['help']}")
                say(f"  Secrets file (chmod 600, git-ignored): {tpl_path}")
                say("  Option A (pass credentials directly, stdin keeps password out of shell history):")
                url_bit = f" --url {url_arg or 'https://cloud.example.com'}" if preset in ("nextcloud", "owncloud", "caldav") else ""
                say(f"    printf '%s' '<app-password>' | atlas.py cal auth --provider {preset} --account {acct}{url_bit} --username you@example.com --password-stdin")
                say("  Option B (edit `brain/_secrets/caldav.env` directly and verify):")
                say(f"    atlas.py cal auth --provider {preset} --account {acct} --verify")
                return

            if user_arg or pw_arg or url_arg:
                _pr, resolved_u = caldav_provider.resolve_preset_url(preset, url=url_arg, username=user_arg)
                if not resolved_u:
                    sys.exit(f"cal auth ({preset}): pass `--url https://...` for this CalDAV server.")
                if not user_arg or not pw_arg:
                    sys.exit(f"cal auth ({preset}): pass both `--username` and `--password` (or `--password-stdin`).")
                saved_p = caldav_provider.save_caldav_account(
                    brain, acct, preset=preset, url=url_arg, username=user_arg, password=pw_arg
                )
                if getattr(args, "skip_verify", False):
                    say(f"Saved {p_info['label']} credentials for '{acct}' into {saved_p} (verification skipped).")
                    return

            dav_prov = caldav_provider.CalDAVProvider(brain)
            try:
                v_res = dav_prov.verify_account(acct)
            except gcal_provider.CalendarProviderError as exc:
                sys.exit(f"cal auth ({preset}) verification failed: {exc}")
            if as_json:
                say(json.dumps(v_res, ensure_ascii=False, indent=2))
                return
            say(f"{p_info['label']} account '{acct}' connected ({v_res['email']}): {v_res['calendars_found']} calendar(s) found.")
            for c in v_res.get("calendars", [])[:12]:
                p_tag = " [primary]" if c.get("primary") else ""
                say(f"  - {c['summary']} ({c['access_role']}){p_tag}")
            say("Next: run `atlas.py cal discover` (dry-run) then `atlas.py cal discover --execute`.")
            return

        acct = gcal_provider.sanitize_account_id(getattr(args, "account", None) or "personal")
        if getattr(args, "client_json", None):
            ok, msg = gcal_provider.import_client_json(brain, args.client_json)
            if not ok:
                sys.exit(f"cal auth failed: {msg}")
            say(f"Imported Google OAuth client JSON into {msg}")
        elif getattr(args, "client_id", None):
            saved = gcal_provider.save_client_credentials(
                brain,
                args.client_id,
                client_secret=getattr(args, "client_secret", None) or "",
                broker_url=getattr(args, "broker_url", None) or "",
            )
            say(f"Saved Google OAuth client credentials into {saved}")
        if getattr(args, "login_hint", None):
            env = gcal_provider.load_gcal_env(brain)
            env[gcal_provider._acct_key(acct, "LOGIN_HINT")] = str(args.login_hint).strip()
            gcal_provider.save_gcal_env(brain, env)
        if getattr(args, "code", None):
            redir = getattr(args, "redirect_uri", None) or "http://127.0.0.1:8765/gcal-callback"
            ok, msg = gcal_provider.gcal_exchange_code(
                brain,
                acct,
                args.code,
                redirect_uri=redir,
                code_verifier=getattr(args, "verifier", None) or "",
                client_id=getattr(args, "client_id", None),
                client_secret=getattr(args, "client_secret", None),
            )
            if not ok:
                sys.exit(f"cal auth failed: {msg}")
            say(f"Google Calendar account '{acct}' connected: {msg}")
            return
        base_url = hk.ensure_oauth_server(start_server=True)
        port_s = base_url.rsplit(":", 1)[-1]
        port_n = int(port_s) if port_s.isdigit() else 8765
        local_cb = f"http://127.0.0.1:{port_n}/gcal-callback"
        cfg = gcal_provider.gcal_oauth_config(brain, account_id=acct, local_redirect_uri=local_cb)
        if not cfg.get("configured"):
            say("Google Calendar OAuth client credentials are not configured yet.")
            say("1. Create an OAuth Desktop-App client in Google Cloud Console (enable Google Calendar API, set Consent Screen to 'In Production' so refresh tokens never expire after 7 days).")
            say(f"2. Import the downloaded JSON: `atlas.py cal auth --account {acct} --client-json ~/Downloads/client_secret_*.json`")
            return
        connect_url = f"{base_url}/gcal-connect?account={acct}"
        say(f"Connect Google Calendar account '{acct}' (1-Click): [📅 Google Calendar verbinden ({acct})]({connect_url})")
        if not getattr(args, "no_browser", False):
            try:
                if os.name == "nt":
                    os.startfile(connect_url)
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", connect_url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                else:
                    import webbrowser
                    webbrowser.open(connect_url)
            except Exception:
                pass
        return

    if action == "discover":
        res = cal_sync.discover_calendars(brain, execute=bool(getattr(args, "execute", False)))
        if as_json:
            say(json.dumps(res, ensure_ascii=False, indent=2))
            return
        if not res.get("ok"):
            sys.exit(f"cal discover: {res.get('error')}")
        say(f"cal discover ({'applied' if res['applied'] else 'dry-run'}): {len(res['layers'])} layer(s) across {', '.join(res['accounts'])}")
        for ly in res["layers"]:
            prov_tag = str(ly.get("provider") or "gcal")
            fb_tag = " [freebusy=off]" if ly.get("freebusy") is False else ""
            say(f"  [{ly['mode']:13s}] [{prov_tag:6s}] calendar/{ly['file']:16s}  <- {ly['account']}:{ly['label']} ({ly['calendar_id']}){fb_tag}")
        subs = res.get("subcalendars_created_or_planned") or {}
        say(f"  Subcalendars: workout={subs.get('workout')} | tasks={subs.get('tasks')}")
        if res.get("duplicates_skipped"):
            say(f"  Shared calendar deduplication: {len(res['duplicates_skipped'])} duplicate view(s) skipped automatically.")
        if res.get("skipped_freebusy_only"):
            for fb_cal in res["skipped_freebusy_only"]:
                say(f"  [!] Skipped freeBusy-only calendar '{fb_cal['summary']}' ({fb_cal['calendar_id']}) in '{fb_cal['account']}' — {fb_cal['hint']}")
        for w in res.get("warnings", []):
            say(f"  [!] {w}")
        if not res["applied"]:
            say("Re-run with `--execute` to write `brain/calendar/sync.yaml` and create layer files + subcalendars.")
        else:
            hk.load_index()
        return

    if action == "sync":
        execute = bool(getattr(args, "execute", False)) and not bool(getattr(args, "dry_run", False))
        res = cal_sync.run_sync(
            brain,
            execute=execute,
            pull_only=bool(getattr(args, "pull_only", False)),
            push_only=bool(getattr(args, "push_only", False)),
            layer_filter=getattr(args, "layer", None) or "",
            allow_bulk_delete=bool(getattr(args, "allow_bulk_delete", False)),
            reformat=bool(getattr(args, "reformat", False)),
        )
        if execute and res.get("ok"):
            hk.load_index()
        if getattr(args, "quiet", False) and not as_json:
            return
        if as_json:
            say(json.dumps(res, ensure_ascii=False, indent=2))
            return
        if not res.get("ok"):
            sys.exit(f"cal sync: {res.get('error')}")
        mode_s = "applied" if res["applied"] else "dry-run"
        say(
            f"cal sync ({mode_s}): "
            f"pull +{res['pulled_new']}/~{res['pulled_updated']}/-{res['pulled_cancelled']} | "
            f"push +{res['pushed_new']}/~{res['pushed_updated']}/-{res['pushed_deleted']} | "
            f"linked={res['auto_linked']} merged={res['smart_merged']} conflicts={res['open_conflicts']}"
        )
        for act in res.get("actions", [])[:40]:
            say(f"  {act}")
        if len(res.get("actions", [])) > 40:
            say(f"  ... (+{len(res['actions']) - 40} more)")
        for w in res.get("warnings", []):
            say(f"  [!] {w}")
        if not res["applied"] and res.get("actions"):
            say("Pass `--execute` to apply these sync actions.")
        return

    if action == "status":
        st = cal_sync.get_sync_ui_summary(brain)
        if as_json:
            say(json.dumps(st, ensure_ascii=False, indent=2))
            return
        say(f"Calendar Sync: {'enabled' if st['enabled'] else ('disabled' if st['configured'] else 'not configured')}")
        if st["accounts"]:
            for a in st["accounts"]:
                s_tag = "connected" if a["connected"] else (a["auth_error"] or "disconnected")
                p_lbl = f"caldav/{a['preset']}" if a.get("provider") == "caldav" and a.get("preset") else (a.get("provider") or "gcal")
                say(f"  Account {a['id']} [{p_lbl}]: {a['email'] or '(no email)'} [{s_tag}]")
        else:
            say("  Accounts: none (run `atlas.py cal auth --account personal` for Google or `atlas.py cal auth --provider icloud` for Apple iCloud)")
        for ly in st["layers"]:
            fb_bit = " [freebusy=off]" if ly.get("freebusy") is False else ""
            say(f"  Layer {ly['id']} ({ly['mode']}, {ly.get('provider', 'gcal')}): {ly['file']} [{ly['label']}]{fb_bit}")
        if st["last_pull_iso"]:
            say(f"  Last pull: {st['last_pull_iso']} | Open conflicts: {st['open_conflicts']}")
        if st["auth_warnings"]:
            say(f"  [!] Auth renewal needed for: {', '.join(st['auth_warnings'])}")
        return

    if action == "list":
        hits = cal_sync.find_event_details(brain, getattr(args, "query", None) or "")
        today = dt.date.today()
        days = int(getattr(args, "days", 30) or 30)
        past = int(getattr(args, "past", 0) or 0)
        lf = (getattr(args, "layer", None) or "").strip().lower()
        inc_done = bool(getattr(args, "include_done", False))
        filtered = []
        for h in hits:
            if not inc_done and h["status"] != "open":
                continue
            if lf and lf not in h["rel"].lower() and lf != h.get("layer_label", "").lower():
                continue
            try:
                sd = dt.date.fromisoformat(h["start"])
                ed = dt.date.fromisoformat(h["end"])
            except ValueError:
                continue
            if ed < today - dt.timedelta(days=past) or sd > today + dt.timedelta(days=days):
                continue
            filtered.append(h)
        if as_json:
            say(json.dumps(filtered, ensure_ascii=False, indent=2))
            return
        if not filtered:
            say("cal list: no matching events.")
            return
        for h in filtered:
            t_s = f"{h['time']} " if h["time"] else ""
            uid_s = f" [{h['atlas_uid']}]" if h["atlas_uid"] else ""
            loc_s = f" @ {h['location']}" if h["location"] else ""
            meet_s = " [Meet]" if h["meet_link"] else ""
            say(f"  {h['start']} {t_s}[{h['kind']}] {h['what']}{loc_s}{meet_s}{uid_s} ({h['rel']})")
        return

    if action == "show":
        q = " ".join(getattr(args, "target", None) or []).strip() or (getattr(args, "query", None) or "")
        if not q:
            sys.exit("cal show: pass an event title substring or atlas_uid.")
        hits = cal_sync.find_event_details(brain, q)
        if as_json:
            say(json.dumps(hits[:5], ensure_ascii=False, indent=2))
            return
        if not hits:
            say(f"cal show: no event matching '{q}'.")
            return
        for h in hits[:5]:
            say(f"=== {h['start']}{'..' + h['end'] if h['end'] != h['start'] else ''} {h['time']} [{h['kind']}] {h['what']} ===")
            say(f"  Source: {h['rel']}:{h['line']} | UID: {h['atlas_uid'] or '(local only)'} | Status: {h['status']}")
            if h["account_id"]:
                say(f"  Remote: account={h['account_id']} calendar={h['calendar_id']}")
            if h["location"]:
                say(f"  Location: {h['location']}")
            if h["meet_link"]:
                say(f"  Video/Meet: {h['meet_link']}")
            if h["organizer"]:
                say(f"  Organizer: {h['organizer']} | My RSVP: {h['self_rsvp'] or '—'}")
            if h["attendees"]:
                atts = ", ".join(f"{a.get('name') or a['email']} ({a['status']})" for a in h["attendees"][:12])
                say(f"  Attendees: {atts}")
            if h["description"]:
                say(f"  Description:\n    " + "\n    ".join(h["description"].splitlines()[:15]))
        return

    if action == "freebusy":
        res = cal_sync.compute_freebusy(
            brain,
            days=int(getattr(args, "days", 7) or 7),
            start_date_iso=getattr(args, "date", None) or "",
            work_start_hour=int(getattr(args, "start_hour", 8) or 8),
            work_end_hour=int(getattr(args, "end_hour", 20) or 20),
            min_slot_minutes=int(getattr(args, "min_min", 30) or 30),
            use_remote=not bool(getattr(args, "local_only", False)),
        )
        if as_json:
            say(json.dumps(res, ensure_ascii=False, indent=2))
            return
        say(f"FreeBusy ({res['start']} .. {res['end']}, window {res['window']}, min {res['min_slot_minutes']}m):")
        for day in res["days"]:
            free_s = ", ".join(f"{s['start']}-{s['end']} ({s['minutes']}m)" for s in day["free"]) or "(fully booked)"
            busy_s = ", ".join(f"{b['start']}-{b['end']}" for b in day["busy"]) or "none"
            say(f"  {day['date']}  FREE: {free_s}  | BUSY: {busy_s}")
        return

    if action == "create":
        title = (getattr(args, "title", None) or " ".join(getattr(args, "target", None) or [])).strip()
        date_s = getattr(args, "date", None) or ""
        if not title or not date_s:
            sys.exit("cal create: require `--title <text>` and `--date <YYYY-MM-DD|tomorrow|+Nd>`.")
        target_iso = cal_engine.parse_target_date(date_s)
        end_date_raw = (getattr(args, "end_date", None) or "").strip()
        end_date_iso = cal_engine.parse_target_date(end_date_raw) if end_date_raw else ""
        raw_atts = getattr(args, "attendees", None) or ""
        att_list = [x.strip() for x in raw_atts.split(",") if x.strip()]
        rrule_arg = (getattr(args, "rrule", None) or "").strip()
        res = cal_sync.create_event_guarded(
            brain,
            title=title,
            date_iso=target_iso,
            time_spec=getattr(args, "time", None) or "",
            end_date_iso=end_date_iso,
            account_id=getattr(args, "account", None) or "",
            calendar_id=getattr(args, "calendar_id", None) or "",
            layer_id=getattr(args, "layer", None) or "",
            location=getattr(args, "location", None) or "",
            description=getattr(args, "description", None) or "",
            attendees=att_list,
            add_meet=bool(getattr(args, "meet", False)),
            recurrence=[rrule_arg] if rrule_arg else None,
            kind=getattr(args, "kind", None) or "event",
            execute=bool(getattr(args, "yes", False)),
        )
        if as_json:
            say(json.dumps(res, ensure_ascii=False, indent=2))
            return
        if not res.get("ok"):
            sys.exit(f"cal create: {res.get('error')}")
        if res.get("dry_run"):
            p = res["preview"]
            say("SAFETY-GATE PREVIEW (not sent yet — pass `--yes` after user approval):")
            say(f"  Sender/Account: {p['sender']} ({p['account']}, {p.get('provider', 'gcal')}) -> {p['layer_file']}")
            say(f"  Event: {p['date']} {p['time']} {p['title']}")
            if p.get("recurrence"):
                say(f"  Recurrence: {', '.join(p['recurrence'])}")
            if p["attendees"]:
                say(f"  Attendees (email invites): {', '.join(p['attendees'])}")
            if p["google_meet"]:
                say("  Google Meet: will generate conference link")
            if p["location"]:
                say(f"  Location: {p['location']}")
            return
        hk.load_index()
        say(f"Created event [{res['atlas_uid']}] in {res['layer_file']}: {res['line']}")
        if res.get("meet_link"):
            say(f"  Google Meet: {res['meet_link']}")
        return

    if action == "rsvp":
        q = " ".join(getattr(args, "target", None) or []).strip() or (getattr(args, "query", None) or "")
        st_val = getattr(args, "status", None) or ""
        if not q or not st_val:
            sys.exit("cal rsvp: pass `<query_or_uid>` and `--status accepted|declined|tentative`.")
        res = cal_sync.rsvp_event_guarded(
            brain, q, st_val,
            execute=bool(getattr(args, "yes", False)),
        )
        if as_json:
            say(json.dumps(res, ensure_ascii=False, indent=2))
            return
        if not res.get("ok"):
            sys.exit(f"cal rsvp: {res.get('error')}")
        if res.get("dry_run"):
            p = res["preview"]
            say("SAFETY-GATE PREVIEW (not sent yet — pass `--yes` after user approval):")
            say(f"  Event: {p['date']} {p['time']} {p['title']} [{p['atlas_uid']}]")
            say(f"  Account: {p['account']} | Organizer: {p['organizer']}")
            say(f"  RSVP: {p['current_rsvp']} -> {p['new_rsvp']}")
            return
        hk.load_index()
        say(f"RSVP updated to '{res['rsvp']}' for {res['title']} [{res['atlas_uid']}].")
        return

    if action == "conflicts":
        if getattr(args, "resolve", None):
            act = getattr(args, "resolve_action", None) or ""
            if not act:
                sys.exit("cal conflicts --resolve <id>: pass `--action link|keep-both|use-atlas|use-remote|use-google|dismiss`.")
            res = cal_sync.resolve_conflict(brain, args.resolve, act)
            if as_json:
                say(json.dumps(res, ensure_ascii=False, indent=2))
                return
            if not res.get("ok"):
                sys.exit(f"cal conflicts: {res.get('error')}")
            hk.load_index()
            say(f"Resolved conflict {args.resolve} via '{act}'.")
            return
        confs = cal_sync.list_conflicts(brain)
        if as_json:
            say(json.dumps(confs, ensure_ascii=False, indent=2))
            return
        if not confs:
            say("cal conflicts: no open calendar sync conflicts.")
            return
        for c in confs:
            say(f"  [{c['id']}] ({c['kind']}, score={c['score']:.2f}) {c['date_iso']} {c['layer_file']}: {c['summary']}")
        say("Resolve with: `atlas.py cal conflicts --resolve <id> --action link|keep-both|use-atlas|use-remote|dismiss`")
        return

    sys.exit(f"cal: unknown action '{action}'.")


def cmd_todo(args):
    _root, brain = paths(args)
    hk = hook_module(brain)
    idx = hk.load_index()
    action = (args.action or "list").lower()
    query = " ".join(args.target or []).strip()

    if action == "list":
        horizon = (args.days if args.days else 365) if args.all else 0
        tasks = hk.actionable_tasks(idx, include_upcoming_days=horizon)
        if not tasks:
            say("todo: no actionable open or overdue tasks")
        else:
            for t in tasks:
                loc = f"{t['rel']}:{t['line']}" if t["line"] else t["rel"]
                k_tag = "[deadline] " if t["kind"] == "deadline" else ""
                say(f"{t['num']:2d}. [{t['badge']}] {k_tag}{t['what']}  [{loc}]")
            if any(t["kind"] == "todo" and t.get("overdue_days", 0) > 0 for t in tasks):
                free_days = cal_engine.suggest_free_days(
                    hk.calendar_items(idx, days=10, past_days=0, include_done=False),
                    horizon_days=7,
                    count=2,
                )
                if free_days:
                    say("Suggested light/free days: " + ", ".join(f"{d['date']} ({d['weekday']})" for d in free_days))
        return

    if action == "review":
        days_rev = int(args.days) if getattr(args, "days", None) else 7
        build_fn = getattr(cal_engine, "build_todo_review", None)
        fmt_fn = getattr(cal_engine, "format_todo_review_md", None)
        if not callable(build_fn):
            sys.exit("todo review: cal_engine.build_todo_review not available.")
        rev = build_fn(brain, days=days_rev)
        if getattr(args, "json", False):
            say(json.dumps(rev, indent=2, ensure_ascii=False))
        elif callable(fmt_fn):
            say(fmt_fn(rev))
        else:
            say(json.dumps(rev, indent=2, ensure_ascii=False))
        return

    if action == "add":
        text = query or (args.text or "").strip()
        if not text:
            sys.exit("todo add: provide item text (e.g. `atlas.py todo add \"Dentist\" --to 2026-11-25 --time 10:15 --kind event`).")
        target_spec = args.to
        req_date = str(hk.settings().get("require_todo_date", "")).strip().lower() in ("true", "yes", "1", "on")
        if (str(target_spec or "").strip().lower() == "auto") or (not target_spec and req_date):
            pick_fn = getattr(cal_engine, "pick_auto_todo_date", None)
            if callable(pick_fn):
                target_spec = pick_fn(brain, priority=args.prio or "med")
            else:
                target_spec = dt.date.today().isoformat()
        res = cal_engine.add_todo_in_brain(
            brain, text, target_date_spec=target_spec, prio=args.prio or "med",
            kind=getattr(args, "kind", None) or "todo", time_spec=getattr(args, "time", None),
            layer_file=getattr(args, "cal_layer", None),
        )
        if not res.get("ok"):
            sys.exit(f"todo add failed: {res.get('error')}")
        hk.load_index()
        say(f"added: {res['entry']}  [{res['rel']}:{res['line']}]")
        return

    rel, ln, what = _resolve_todo_target(hk, idx, query, file_rel=args.file, line_no=args.line)
    if action in ("done", "skip", "reopen"):
        st_map = {"done": "done", "skip": "skipped", "reopen": "open"}
        res = cal_engine.toggle_todo_in_brain(brain, rel, line_no=ln, what=what, target_status=st_map[action])
        if not res.get("ok"):
            sys.exit(f"todo {action} failed: {res.get('error')}")
        hk.load_index()
        say(f"{res['status']}: {what or rel}  [{res['rel']}:{res['line']}]")
        return

    if action == "move":
        if not args.to:
            sys.exit("todo move: pass `--to <YYYY-MM-DD|+Nd|+Nw|tomorrow>`.")
        res = cal_engine.reschedule_task_in_brain(brain, rel, args.to, line_no=ln, what=what)
        if not res.get("ok"):
            sys.exit(f"todo move failed: {res.get('error')}")
        hk.load_index()
        kind_lbl = "scheduled" if res.get("promoted") else "rescheduled"
        say(f"{kind_lbl} -> {res['date']}: {what or rel}  [{res['rel']}:{res['line']}]")
        return

    if action == "unschedule":
        res = cal_engine.unschedule_todo_in_brain(brain, rel, line_no=ln, what=what, prio=args.prio or "med")
        if not res.get("ok"):
            sys.exit(f"todo unschedule failed: {res.get('error')}")
        hk.load_index()
        say(f"unscheduled -> Open To-Dos: {res['text']}  [{res['rel']}:{res['line']}]")
        return


