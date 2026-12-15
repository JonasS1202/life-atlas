"""Atlas hook for Claude Code and Google Antigravity. Python 3 standard library only. Fail-open.

Registered by `atlas.py wire` (project scope: <ROOT>/.claude/settings.json, <ROOT>/.agents/hooks.json):
  python -I <ROOT>/brain/_atlas/hooks/atlas_hook.py <agent> <event>
    agent: claude | antigravity
    event: session       (Claude SessionStart,      Antigravity SessionStart warm-up)
           prompt        (Claude UserPromptSubmit,  Antigravity PreInvocation, first invocation of a turn only)
           pre_tool_use  (Claude PreToolUse,        Antigravity PreToolUse — Charter §2/§4 & Calendar pre-write guard)
           stop          (Claude Stop,              Antigravity Stop)

session:      heartbeat `Atlas · ok`; pull the brain from its remote; once a day (settings) a briefing with actionable task
              check-in (done / reschedule / tackle now), upcoming calendar items, inbox, due maintenance/update checks,
              things Antigravity's /learn wrote outside Atlas, one question; in other chats only what is overdue or due today.
              In Antigravity, `SessionStart` warms up git/index/calendar server and `PreInvocation` (`invocationNum == 0`,
              first turn of each conversation/day) injects `session_text` via `systemMessage` so briefings are never lost.
prompt:       ROUTING first (project named by name, alias, folder, path, or the chat's folder; once per chat), learning
              signals ("remember", "from now on", corrections), then knowledge hints with their one-line summary.
              Prints nothing when nothing matches.
pre_tool_use: ultra-fast (<25 ms, zero atlas_lib imports) Charter §2 (`brain/_atlas/` write block), Charter §4
              (`brain/_secrets/` & OS/browser credential store block), and `brain/calendar/*.md` mass-deletion guard.
stop:         daily log line from the `Atlas:` line; auto-commit and push the brain; remind the agent to file what it
              learned (always after a learning signal, otherwise throttled; settings `reminder`).

Behaviour switches live in brain/settings.md (frontmatter). Any error ends with exit code 0 and no output.
"""
import os
import sys

sys.dont_write_bytecode = True

_PRE_PARSED_DATA = None
_PRE_RAW_STDIN = None
_PRE_TRANSCRIPT_INFO = None
_AUTOMATED_BYTES = (b"<task-notification>", b"[SYSTEM NOTIFICATION", b"Subagent hand-back", b"<side-sessions-event>")
_FAST_BRAIN = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
_WARMUP_COOLDOWN_S = 30.0
_WORKER_ROLES = frozenset(("subagent", "worker", "swarm_worker", "monitor", "verifier"))
_WORKER_MSG_MARKERS = (
    "[swarm]",
    "[board]",
    "[monitor]",
    "You have just started. Your assignment",
    "[Message] timestamp=",
)
_BRAIN_MUTATING_TOOLS = frozenset((
    "write", "write_file", "write_to_file",
    "edit", "multiedit", "edit_file", "replace_file_content", "multi_replace_file_content",
))
_BRAIN_SHELL_TOOLS = frozenset(("bash", "run_command", "run_shell_command"))


def _is_native_subagent_payload(data):
    """Detect explicit subagent/swarm metadata if provided by the host agent runtime."""
    if not isinstance(data, dict):
        return False
    if data.get("isSubagent") is True or data.get("is_subagent") is True:
        return True
    if (
        data.get("parentConversationId")
        or data.get("parent_conversation_id")
        or data.get("swarmName")
        or data.get("swarmId")
    ):
        return True
    role = str(data.get("agentRole") or data.get("agentType") or data.get("agent_type") or "").strip().lower()
    return role in _WORKER_ROLES


def _has_worker_marker(text):
    if not text:
        return False
    return any(m in text for m in _WORKER_MSG_MARKERS)


def _tool_call_touches_brain(tc, brain_norm):
    if not isinstance(tc, dict):
        return False
    tlow = str(tc.get("name") or "").strip().lower()
    args = tc.get("args")
    if isinstance(args, str):
        try:
            args = _fast_json_loads(args)
        except Exception:
            args = {}
    if not isinstance(args, dict):
        return False
    if tlow in _BRAIN_MUTATING_TOOLS:
        raw_p = str(
            args.get("file_path") or args.get("path") or args.get("Path")
            or args.get("TargetFile") or args.get("AbsolutePath") or ""
        ).strip()
        if not raw_p:
            return False
        p_slash = raw_p.replace("\\", "/").lower()
        if p_slash.startswith("brain/") or "/brain/" in p_slash:
            return True
        if brain_norm:
            try:
                p_norm = os.path.normcase(os.path.normpath(os.path.expanduser(raw_p)))
                if _ptu_is_under(p_norm, brain_norm):
                    return True
            except Exception:
                pass
        return False
    if tlow in _BRAIN_SHELL_TOOLS:
        cmd = str(args.get("command") or args.get("CommandLine") or "").replace("\\", "/").lower()
        return ("atlas.py" in cmd) or ("brain/" in cmd) or ("/brain" in cmd)
    return False


def _inspect_ag_transcript_state(transcript_path, brain_dir=None):
    """Fast, pure-stdlib inspection of an Antigravity `transcript.jsonl` (head 32 KB + tail 200 KB).

    Distinguishes real user conversations (`USER_INPUT` at step 0) from `/swarm` workers,
    background subagents (0 `USER_INPUT` steps, system `[swarm]`/`[board]`/`[Message]` dispatch),
    and board/monitor wakeups (no new `USER_INPUT` after trailing system messages).
    """
    info = {
        "exists": False,
        "has_user_input": False,
        "last_user_step": None,
        "last_user_text": "",
        "started_as_worker": False,
        "last_step_is_user": False,
        "trailing_worker_wakeup": False,
        "touched_brain": False,
    }
    if not transcript_path or not isinstance(transcript_path, str):
        return info
    try:
        st_f = os.stat(transcript_path)
    except OSError:
        return info
    size = st_f.st_size
    if size <= 0:
        return info
    info["exists"] = True
    try:
        with open(transcript_path, "rb") as fh:
            if size <= 256_000:
                head_lines = fh.read().decode("utf-8", errors="replace").splitlines()
                tail_lines = head_lines
                same_slice = True
            else:
                head_raw = fh.read(32_768).decode("utf-8", errors="replace").splitlines()
                if head_raw:
                    head_raw = head_raw[:-1]  # drop potentially truncated trailing line
                fh.seek(max(0, size - 200_000))
                tail_raw = fh.read().decode("utf-8", errors="replace").splitlines()
                if tail_raw:
                    tail_raw = tail_raw[1:]  # drop potentially truncated leading line
                head_lines = head_raw
                tail_lines = tail_raw
                same_slice = False
    except OSError:
        return info

    def _parse_rows(lines):
        out = []
        for ln in lines:
            s = ln.strip()
            if not s or not s.startswith("{"):
                continue
            try:
                obj = _fast_json_loads(s)
                if isinstance(obj, dict):
                    out.append(obj)
            except Exception:
                continue
        return out

    head_rows = _parse_rows(head_lines)
    tail_rows = head_rows if same_slice else _parse_rows(tail_lines)
    if not head_rows and not tail_rows:
        return info

    # 1. Inspect head to see whether conversation started as a user chat or as a worker/subagent
    head_has_ui = any(r.get("type") == "USER_INPUT" for r in head_rows)
    first_non_hook = next((r for r in head_rows if r.get("source") != "SYSTEM_SDK"), None)
    if first_non_hook is not None:
        if first_non_hook.get("type") == "SYSTEM_MESSAGE" and first_non_hook.get("source") == "SYSTEM":
            if _has_worker_marker(str(first_non_hook.get("content") or "")):
                info["started_as_worker"] = True
        elif first_non_hook.get("type") != "USER_INPUT" and not head_has_ui:
            info["started_as_worker"] = True

    # 2. Inspect tail for latest USER_INPUT, trailing worker/board wakeups, and brain/ mutations
    brain_norm = os.path.normcase(os.path.normpath(brain_dir or _FAST_BRAIN))
    last_ui_idx = -1
    for i, r in enumerate(tail_rows):
        if r.get("type") == "USER_INPUT":
            last_ui_idx = i
            s_idx = r.get("step_index")
            info["last_user_step"] = s_idx if isinstance(s_idx, int) else i
            info["last_user_text"] = str(r.get("content") or "").strip()[:200]
        if not info["touched_brain"] and r.get("type") == "PLANNER_RESPONSE":
            for tc in (r.get("tool_calls") or ()):
                if _tool_call_touches_brain(tc, brain_norm):
                    info["touched_brain"] = True
                    break

    info["has_user_input"] = head_has_ui or (last_ui_idx >= 0)
    if not info["has_user_input"]:
        info["started_as_worker"] = True

    last_non_hook = next((r for r in reversed(tail_rows) if r.get("source") != "SYSTEM_SDK"), None)
    if last_non_hook is not None and last_non_hook.get("type") == "USER_INPUT":
        info["last_step_is_user"] = True

    check_rows = tail_rows[last_ui_idx + 1:] if last_ui_idx >= 0 else (tail_rows if head_has_ui else [])
    for r in check_rows:
        if r.get("type") == "SYSTEM_MESSAGE" and r.get("source") == "SYSTEM":
            if _has_worker_marker(str(r.get("content") or "")):
                info["trailing_worker_wakeup"] = True
                break
    return info


def _should_skip_ag_prompt(data, tinfo=None):
    """Return True when an Antigravity `PreInvocation` belongs to a Swarm worker, subagent, or system wakeup."""
    if _is_native_subagent_payload(data):
        return True
    prompt = str(data.get("lastUserInput") or "")
    tp = data.get("transcriptPath") or ""
    if tinfo is None and tp:
        tinfo = _inspect_ag_transcript_state(tp)
    if not prompt.strip():
        # Allow empty text ONLY when the latest transcript step is an explicit USER_INPUT (e.g. attachment-only).
        return not bool(tinfo and tinfo.get("last_step_is_user"))
    if tinfo and tinfo.get("exists"):
        if tinfo.get("started_as_worker") and not tinfo.get("has_user_input"):
            return True
        if tinfo.get("trailing_worker_wakeup"):
            return True
    return False


def _ptu_is_under(path_norm, root_norm):
    return path_norm == root_norm or path_norm.startswith(root_norm + os.sep)


def _ptu_count_cal_boxes(text):
    open_n = 0
    closed_n = 0
    for ln in (text or "").splitlines():
        s = ln.lstrip()
        if s.startswith("- [ ] "):
            if "[workout" not in s.lower():
                open_n += 1
        elif s.startswith(("- [x] ", "- [X] ", "- [-] ")):
            closed_n += 1
    return open_n, closed_n


def _ptu_split_shell_subs_with_seps(cmd_str):
    """Split shell command into `(subcmd, trailing_sep)` pairs outside quotes, preserving `>|`."""
    parts = []
    cur = []
    i = 0
    n = len(cmd_str)
    quote = ""
    while i < n:
        ch = cmd_str[i]
        if quote == "'":
            cur.append(ch)
            if ch == "'":
                quote = ""
            i += 1
        elif quote == '"':
            if ch == "\\" and i + 1 < n:
                cur.append(ch)
                cur.append(cmd_str[i + 1])
                i += 2
                continue
            cur.append(ch)
            if ch == '"':
                quote = ""
            i += 1
        elif ch == "\\" and i + 1 < n:
            cur.append(ch)
            cur.append(cmd_str[i + 1])
            i += 2
        elif ch in ("'", '"'):
            quote = ch
            cur.append(ch)
            i += 1
        elif ch in (";", "\n"):
            parts.append(("".join(cur), ch))
            cur = []
            i += 1
        elif ch in ("&", "|") and i + 1 < n and cmd_str[i + 1] == ch:
            parts.append(("".join(cur), ch + ch))
            cur = []
            i += 2
        elif ch == "|" and not (cur and cur[-1] == ">"):
            parts.append(("".join(cur), ch))
            cur = []
            i += 1
        else:
            cur.append(ch)
            i += 1
    if cur:
        parts.append(("".join(cur), ""))
    return parts


def _ptu_split_shell_subs(cmd_low):
    return [sub for sub, _sep in _ptu_split_shell_subs_with_seps(cmd_low)]


def _ptu_has_seg(text, seg):
    for tok in text.replace('"', " ").replace("'", " ").replace("=", " ").split():
        t = tok.strip("()[]{}<>.,;:")
        if t == seg or t.startswith(seg + "/") or ("/" + seg + "/") in t or t.endswith("/" + seg):
            return True
    return False


def _ptu_is_writable_atlas_rel(rel_path):
    """Return True if `rel_path` (relative to `brain/_atlas/`) is legitimately agent-writable.

    Allows:
    - `memory/...` (explicitly classified as Grown in Charter §2, e.g. `MEMORY.md`)
    - `migrations/...` plan/install files (e.g. `<run>/plan.json`, `progress.md`, `mapping.md`),
      while keeping undo journals (`*.jsonl`) and rollback/conflict folders (`backup`, `*-backup`,
      `conflicts`) strictly protected.
    """
    rel = (rel_path or "").replace("\\", "/").strip().lstrip("/").lower()
    if not rel or rel == ".":
        return False
    segs = [seg for seg in rel.split("/") if seg and seg != "."]
    if not segs or ".." in segs:
        return False
    head = segs[0]
    if head == "memory":
        return len(segs) >= 2
    if head == "migrations":
        if len(segs) < 2:
            return False
        if any(seg in ("backup", "conflicts") or seg.endswith("-backup") for seg in segs[1:]):
            return False
        if segs[-1].endswith(".jsonl"):
            return False
        return True
    return False


def _ptu_has_protected_atlas_seg(text):
    for tok in text.replace('"', " ").replace("'", " ").replace("=", " ").split():
        t = tok.strip("()[]{}<>.,;:")
        if t == "_atlas" or t.endswith("/_atlas"):
            return True
        if t.startswith("_atlas/"):
            if not _ptu_is_writable_atlas_rel(t[7:]):
                return True
        elif "/_atlas/" in t:
            after = t.split("/_atlas/", 1)[1]
            if not _ptu_is_writable_atlas_rel(after):
                return True
    return False


def _ptu_unquoted_redir_targets(s):
    """Extract targets of unquoted shell output redirections (`>`, `>>`, `>|`, `1>`, `2>`, `&>`, `>& file`), ignoring `>` inside quotes."""
    targets = []
    i = 0
    n = len(s)
    quote = ""
    while i < n:
        ch = s[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            i += 1
        elif quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = ""
            i += 1
        elif ch == "\\" and i + 1 < n:
            i += 2
        elif ch in ("'", '"'):
            quote = ch
            i += 1
        elif ch == ">":
            j = i + 1
            if j < n and s[j] in (">", "|"):
                j += 1
            if j < n and s[j] == "&":
                k = j + 1
                if k < n and (s[k].isdigit() or s[k] == "-"):
                    i = k + 1
                    continue
                j = k
            while j < n and s[j] in (" ", "\t"):
                j += 1
            if j < n and s[j] == "&":
                k = j + 1
                if k < n and (s[k].isdigit() or s[k] == "-"):
                    i = k + 1
                    continue
                j = k
                while j < n and s[j] in (" ", "\t"):
                    j += 1
            buf = []
            tq = ""
            while j < n:
                c2 = s[j]
                if tq:
                    if c2 == "\\" and tq == '"' and j + 1 < n:
                        buf.append(s[j + 1])
                        j += 2
                        continue
                    if c2 == tq:
                        tq = ""
                        j += 1
                        continue
                    buf.append(c2)
                    j += 1
                elif c2 in ("'", '"'):
                    tq = c2
                    j += 1
                elif c2 in (" ", "\t", "\r", "\n", ";", "|", "&", ">", "<"):
                    break
                else:
                    buf.append(c2)
                    j += 1
            tok = "".join(buf).strip()
            if tok and not tok.startswith(("/dev/null", "$null")) and tok != "nul":
                targets.append(tok)
            i = j
        else:
            i += 1
    return targets


def _ptu_extract_cmd_subs(s):
    """Extract inner commands from active (non-single-quoted) `$(...)` and backtick command substitutions."""
    subs = []
    i = 0
    n = len(s)
    quote = ""
    while i < n:
        ch = s[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            i += 1
        elif ch == "\\" and i + 1 < n:
            i += 2
        elif ch == "'" and not quote:
            quote = "'"
            i += 1
        elif ch == '"':
            quote = "" if quote == '"' else '"'
            i += 1
        elif ch == "$" and i + 1 < n and s[i + 1] == "(":
            j = i + 2
            depth = 1
            sq = ""
            while j < n and depth > 0:
                c2 = s[j]
                if sq == "'":
                    if c2 == "'":
                        sq = ""
                    j += 1
                elif sq == '"':
                    if c2 == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if c2 == '"':
                        sq = ""
                    j += 1
                elif c2 == "\\" and j + 1 < n:
                    j += 2
                elif c2 in ("'", '"'):
                    sq = c2
                    j += 1
                elif c2 == "(":
                    depth += 1
                    j += 1
                elif c2 == ")":
                    depth -= 1
                    if depth == 0:
                        break
                    j += 1
                else:
                    j += 1
            inner = s[i + 2:j].strip()
            if inner:
                subs.append(inner)
            i = j + 1
        elif ch == "`":
            j = i + 1
            buf = []
            while j < n:
                c2 = s[j]
                if c2 == "\\" and j + 1 < n:
                    buf.append(s[j + 1])
                    j += 2
                    continue
                if c2 == "`":
                    break
                buf.append(c2)
                j += 1
            inner = "".join(buf).strip()
            if inner:
                subs.append(inner)
            i = j + 1
        else:
            i += 1
    return subs


def _ptu_tokenize_shell(s):
    """Lightweight quote-aware shell tokenizer (stdlib-free, preserves unquoted payload for `-c`/`-e`)."""
    toks = []
    cur = []
    i = 0
    n = len(s)
    quote = ""
    in_tok = False
    while i < n:
        ch = s[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            else:
                cur.append(ch)
            i += 1
        elif quote == '"':
            if ch == "\\" and i + 1 < n:
                cur.append(s[i + 1])
                i += 2
                continue
            if ch == '"':
                quote = ""
            else:
                cur.append(ch)
            i += 1
        elif ch == "\\" and i + 1 < n:
            cur.append(s[i + 1])
            in_tok = True
            i += 2
        elif ch in ("'", '"'):
            quote = ch
            in_tok = True
            i += 1
        elif ch in (" ", "\t", "\r", "\n"):
            if in_tok:
                toks.append("".join(cur))
                cur = []
                in_tok = False
            i += 1
        else:
            cur.append(ch)
            in_tok = True
            i += 1
    if in_tok:
        toks.append("".join(cur))
    return toks


def _ptu_extract_inline_code_with_rest(args, flag_chars, long_flags=(), val_flags=()):
    """Extract `(inline_code, trailing_args)` from `-c code ...`, `-Ic code ...`, `-ccode ...`, or `--eval ...`."""
    i = 0
    n = len(args)
    fc_set = set(flag_chars)
    while i < n:
        a = args[i]
        a_low = a.lower()
        if a == "--":
            break
        if a_low in long_flags:
            if i + 1 < n:
                return args[i + 1], args[i + 2:]
            return "", []
        for lf in long_flags:
            if a_low.startswith(lf + "="):
                return a.split("=", 1)[1], args[i + 1:]
        if len(a) == 2 and a[0] == "-" and a[1] in fc_set:
            if i + 1 < n:
                return args[i + 1], args[i + 2:]
            return "", []
        if a.startswith("-") and not a.startswith("--") and len(a) > 2:
            if a[1] in fc_set:
                return a[2:], args[i + 1:]
            # Combined short flags ending with flag_char (e.g. `-Ic`, `-lc`, `-ibc`)
            if a[1:].isalpha() and a[-1] in fc_set and not any(ch in val_flags for ch in (f"-{c}" for c in a[1:-1])):
                if i + 1 < n:
                    return args[i + 1], args[i + 2:]
                return "", []
        if a in val_flags or a_low in val_flags:
            i += 2
            continue
        if a.startswith("-") or a.startswith("+"):
            i += 1
            continue
        # First positional argument (script filename) ends interpreter option parsing
        break
    return None, []


_PTU_CRED_MARKERS = (
    "/.ssh", "~/.ssh", "/.aws", "~/.aws", "/.gnupg", "~/.gnupg",
    "/.password-store", "~/.password-store", "/.netrc", "~/.netrc",
    "login data", "logins.json", "key4.db", "key3.db",
)


def _ptu_has_cred_ref(text_low):
    return any(m in text_low for m in _PTU_CRED_MARKERS) or _ptu_has_seg(text_low, "_secrets")


def _ptu_extract_sh_c(args):
    """Extract `(command_string, pos_args)` from POSIX `sh`/`bash`/`zsh`/`dash` args (`-c`, `-c --`, `-c -e`, `-ce`, `-co opt`, `-O opt -c`, `--rcfile f -c`)."""
    has_c = False
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if a == "--":
            i += 1
            break
        if a in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
            i += 2
            continue
        if a.startswith("--"):
            i += 1
            continue
        if a.startswith("-") and len(a) >= 2:
            if a[1:].isalpha():
                if "c" in a[1:]:
                    has_c = True
                if a[-1] in ("o", "O"):
                    i += 2
                else:
                    i += 1
                continue
            if a[1] == "c":
                return a[2:], args[i + 1:]
            i += 1
            continue
        if a.startswith("+") and len(a) >= 2:
            if a[1:].isalpha() and a[-1] in ("o", "O"):
                i += 2
            else:
                i += 1
            continue
        break
    if has_c and i < n:
        return args[i], args[i + 1:]
    return None, []


def _ptu_extract_perl_inline_code(args):
    """Extract all `-e`/`-E` inline code blocks from `perl` args (stopping at `--` or first script file)."""
    snippets = []
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if a == "--":
            break
        if a in ("-e", "-E"):
            if i + 1 < n:
                snippets.append(args[i + 1])
                i += 2
                continue
            snippets.append("")
            break
        if a in ("-I", "-M", "-m", "-x", "-C"):
            i += 2
            continue
        if a.startswith("-") and not a.startswith("--") and len(a) > 2:
            if a[1] in ("e", "E"):
                snippets.append(a[2:])
                i += 1
                continue
            found_e = False
            for fi, ch in enumerate(a[1:]):
                if ch in ("I", "M", "m"):
                    break
                if ch in ("e", "E"):
                    rest = a[fi + 2:]
                    if rest:
                        snippets.append(rest)
                        i += 1
                    elif i + 1 < n:
                        snippets.append(args[i + 1])
                        i += 2
                    else:
                        snippets.append("")
                        i += 1
                    found_e = True
                    break
            if found_e:
                continue
        if a.startswith("-"):
            i += 1
            continue
        break
    return "\n".join(snippets) if snippets else None


def _ptu_extract_herestring(s_orig):
    """Extract payload of an unquoted `<<<` here-string, or None."""
    i = 0
    n = len(s_orig)
    quote = ""
    while i < n:
        ch = s_orig[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            i += 1
        elif quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = ""
            i += 1
        elif ch == "\\" and i + 1 < n:
            i += 2
        elif ch in ("'", '"'):
            quote = ch
            i += 1
        elif ch == "<" and s_orig[i:i + 3] == "<<<":
            rest = s_orig[i + 3:].lstrip(" \t")
            toks = _ptu_tokenize_shell(rest)
            return toks[0] if toks else ""
        else:
            i += 1
    return None


def _ptu_extract_heredoc_delim(s_orig):
    """Extract delimiter token of an unquoted `<<` / `<<-` heredoc (ignoring `<<<`), or None."""
    i = 0
    n = len(s_orig)
    quote = ""
    while i < n:
        ch = s_orig[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            i += 1
        elif quote == '"':
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                quote = ""
            i += 1
        elif ch == "\\" and i + 1 < n:
            i += 2
        elif ch in ("'", '"'):
            quote = ch
            i += 1
        elif ch == "<" and s_orig[i:i + 2] == "<<" and s_orig[i:i + 3] != "<<<":
            j = i + 2
            if j < n and s_orig[j] == "-":
                j += 1
            rest = s_orig[j:].lstrip(" \t")
            buf = []
            tq = ""
            k = 0
            rn = len(rest)
            while k < rn:
                c2 = rest[k]
                if tq:
                    if c2 == tq:
                        tq = ""
                        k += 1
                        continue
                    buf.append(c2)
                    k += 1
                elif c2 in ("'", '"'):
                    tq = c2
                    k += 1
                elif c2 == "\\" and k + 1 < rn:
                    buf.append(rest[k + 1])
                    k += 2
                elif c2 in (" ", "\t", "\r", "\n", ";", "|", "&", ">", "<"):
                    break
                else:
                    buf.append(c2)
                    k += 1
            delim = "".join(buf).strip()
            return delim or None
        else:
            i += 1
    return None


def _ptu_extract_inline_code(args, flag_char):
    """Extract inline code from `-c code`, `-Ic code`, or attached `-ccode` args."""
    code, _rest = _ptu_extract_inline_code_with_rest(args, flag_char)
    return code


def _ptu_expand_sh_vars(sub_str, pos_args, vars_map):
    """Expand POSIX positional params (`$0`..`$9`, `${1}`, `$@`, `$*`), tracked vars, and bash arrays (`${a[0]}`, `${a[@]}`) outside single quotes."""
    if "$" not in sub_str:
        return sub_str

    def _fmt(val, in_dq):
        if in_dq:
            return val
        if not val:
            return ""
        if any(c in val for c in (" ", "\t", "\r", "\n", ";", "|", "&", ">", "<")):
            return '"' + val.replace('"', '\\"') + '"'
        return val

    def _lookup_pos(idx):
        return pos_args[idx] if 0 <= idx < len(pos_args) else ""

    def _lookup_at(in_dq, standalone_dq):
        items = pos_args[1:]
        if not items:
            return ""
        if standalone_dq:
            return '" "'.join(it.replace('"', '\\"') for it in items)
        if in_dq:
            return " ".join(items)
        return " ".join(_fmt(it, False) for it in items)

    def _lookup_var(name, idx_expr, in_dq, standalone_dq):
        if name not in vars_map:
            return None
        val = vars_map[name]
        if isinstance(val, list):
            if idx_expr in ("@", "*"):
                if not val:
                    return ""
                if standalone_dq:
                    return '" "'.join(it.replace('"', '\\"') for it in val)
                if in_dq:
                    return " ".join(val)
                return " ".join(_fmt(it, False) for it in val)
            if idx_expr and idx_expr.isdigit():
                ai = int(idx_expr)
                return _fmt(val[ai] if 0 <= ai < len(val) else "", in_dq)
            if idx_expr:
                return _fmt(_ptu_pick_atlas_loop_val(val), in_dq)
            return _fmt(val[0] if val else "", in_dq)
        return _fmt(val, in_dq)

    out = []
    i = 0
    n = len(sub_str)
    quote = ""
    while i < n:
        ch = sub_str[i]
        if quote == "'":
            out.append(ch)
            if ch == "'":
                quote = ""
            i += 1
        elif ch == "\\" and i + 1 < n:
            out.append(ch)
            out.append(sub_str[i + 1])
            i += 2
        elif quote == '"':
            if ch == '"':
                quote = ""
                out.append(ch)
                i += 1
            elif ch == "$" and i + 1 < n:
                nxt = sub_str[i + 1]
                if nxt.isdigit():
                    out.append(_fmt(_lookup_pos(int(nxt)), True))
                    i += 2
                elif nxt in ("@", "*"):
                    standalone = (i >= 1 and sub_str[i - 1] == '"' and i + 2 < n and sub_str[i + 2] == '"')
                    out.append(_lookup_at(True, standalone))
                    i += 2
                elif nxt == "{":
                    end = sub_str.find("}", i + 2)
                    if end > i + 2:
                        expr = sub_str[i + 2:end]
                        k = 0
                        while k < len(expr) and expr[k] not in (":", "-", "+", "=", "?", "%", "#", "/", "["):
                            k += 1
                        name = expr[:k]
                        idx_expr = ""
                        if k < len(expr) and expr[k] == "[":
                            rb = expr.find("]", k + 1)
                            if rb > k + 1:
                                idx_expr = expr[k + 1:rb].strip()
                        standalone = (i >= 1 and sub_str[i - 1] == '"' and end + 1 < n and sub_str[end + 1] == '"')
                        if name.isdigit():
                            out.append(_fmt(_lookup_pos(int(name)), True))
                        elif name in ("@", "*"):
                            out.append(_lookup_at(True, standalone))
                        else:
                            resolved = _lookup_var(name, idx_expr, True, standalone)
                            out.append(resolved if resolved is not None else sub_str[i:end + 1])
                        i = end + 1
                    else:
                        out.append(ch)
                        i += 1
                elif nxt.isalpha() or nxt == "_":
                    k = i + 2
                    while k < n and (sub_str[k].isalnum() or sub_str[k] == "_"):
                        k += 1
                    name = sub_str[i + 1:k]
                    resolved = _lookup_var(name, "", True, False)
                    out.append(resolved if resolved is not None else sub_str[i:k])
                    i = k
                else:
                    out.append(ch)
                    i += 1
            else:
                out.append(ch)
                i += 1
        elif ch in ("'", '"'):
            quote = ch
            out.append(ch)
            i += 1
        elif ch == "$" and i + 1 < n:
            nxt = sub_str[i + 1]
            if nxt.isdigit():
                out.append(_fmt(_lookup_pos(int(nxt)), False))
                i += 2
            elif nxt in ("@", "*"):
                out.append(_lookup_at(False, False))
                i += 2
            elif nxt == "{":
                end = sub_str.find("}", i + 2)
                if end > i + 2:
                    expr = sub_str[i + 2:end]
                    k = 0
                    while k < len(expr) and expr[k] not in (":", "-", "+", "=", "?", "%", "#", "/", "["):
                        k += 1
                    name = expr[:k]
                    idx_expr = ""
                    if k < len(expr) and expr[k] == "[":
                        rb = expr.find("]", k + 1)
                        if rb > k + 1:
                            idx_expr = expr[k + 1:rb].strip()
                    if name.isdigit():
                        out.append(_fmt(_lookup_pos(int(name)), False))
                    elif name in ("@", "*"):
                        out.append(_lookup_at(False, False))
                    else:
                        resolved = _lookup_var(name, idx_expr, False, False)
                        out.append(resolved if resolved is not None else sub_str[i:end + 1])
                    i = end + 1
                else:
                    out.append(ch)
                    i += 1
            elif nxt.isalpha() or nxt == "_":
                k = i + 2
                while k < n and (sub_str[k].isalnum() or sub_str[k] == "_"):
                    k += 1
                name = sub_str[i + 1:k]
                resolved = _lookup_var(name, "", False, False)
                out.append(resolved if resolved is not None else sub_str[i:k])
                i = k
            else:
                out.append(ch)
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _ptu_pick_atlas_loop_val(items):
    """Choose the most sensitive item in a shell `for`/array list (cred > protected `_atlas` > any `_atlas` > joined)."""
    for it in items:
        if _ptu_has_cred_ref(it.lower()):
            return it
    for it in items:
        if _ptu_has_protected_atlas_seg(it.lower()):
            return it
    for it in items:
        if _ptu_has_seg(it.lower(), "_atlas"):
            return it
    return " ".join(items)


def _ptu_parse_sh_array_assign(exp_s):
    """If `exp_s` is a bash array assignment (`a=(...)` or `declare -a a=(...)`), return `(name, [items])`, else None."""
    s = exp_s.strip()
    for kw in ("export ", "local ", "readonly ", "declare ", "typeset "):
        if s.startswith(kw):
            s = s[len(kw):].lstrip()
            while s.startswith("-"):
                sp = s.find(" ")
                if sp < 0:
                    return None
                s = s[sp + 1:].lstrip()
            break
    eq = s.find("=")
    if eq <= 0 or eq + 1 >= len(s) or s[eq + 1] != "(":
        return None
    name = s[:eq]
    if not name.isidentifier():
        return None
    j = eq + 2
    n = len(s)
    quote = ""
    while j < n:
        ch = s[j]
        if quote == "'":
            if ch == "'":
                quote = ""
            j += 1
        elif quote == '"':
            if ch == "\\" and j + 1 < n:
                j += 2
                continue
            if ch == '"':
                quote = ""
            j += 1
        elif ch == "\\" and j + 1 < n:
            j += 2
        elif ch in ("'", '"'):
            quote = ch
            j += 1
        elif ch == ")":
            return name, _ptu_tokenize_shell(s[eq + 2:j])
        else:
            j += 1
    return None


def _ptu_expand_sh_pos_args_with_vars(inner_sh, pos_args, init_vars=None):
    """Expand positional params (`$0`..`$9`, `$@`, `shift`, `set --`), `for` loops, bash arrays, and `var=val` assignments."""
    cur_pos = list(pos_args or ())
    vars_map = dict(init_vars) if init_vars else {}
    out = []
    _ctrl_prefixes = frozenset(("if", "then", "do", "else", "elif", "{"))
    for sub, sep in _ptu_split_shell_subs_with_seps(inner_sh):
        exp = _ptu_expand_sh_vars(sub, cur_pos, vars_map) if (cur_pos or vars_map) else sub
        out.append(exp)
        if sep:
            out.append(sep)
        exp_s = exp.strip()
        arr_assign = _ptu_parse_sh_array_assign(exp_s)
        if arr_assign is not None:
            vars_map[arr_assign[0]] = arr_assign[1]
            continue
        toks = _ptu_tokenize_shell(exp_s)
        while toks and toks[0] in _ctrl_prefixes:
            toks = toks[1:]
        if not toks:
            continue
        t0 = toks[0]
        if t0 == "shift":
            cnt = int(toks[1]) if (len(toks) >= 2 and toks[1].isdigit()) else 1
            if cur_pos:
                cur_pos = cur_pos[:1] + cur_pos[1 + cnt:]
            continue
        if t0 == "set":
            si = 1
            while si < len(toks) and toks[si] != "--" and (toks[si].startswith("-") or toks[si].startswith("+")):
                flag = toks[si]
                if len(flag) >= 2 and flag[1:].isalpha() and flag[-1] == "o":
                    si += 2
                else:
                    si += 1
            if si < len(toks) and toks[si] == "--":
                cur_pos = [cur_pos[0] if cur_pos else "_"] + toks[si + 1:]
            continue
        if t0 == "for" and len(toks) >= 2 and toks[1].isidentifier():
            if len(toks) == 2:
                if cur_pos[1:]:
                    vars_map[toks[1]] = _ptu_pick_atlas_loop_val(cur_pos[1:])
            elif len(toks) >= 4 and toks[2] == "in":
                vars_map[toks[1]] = _ptu_pick_atlas_loop_val(toks[3:])
            continue
        start_i = 1 if t0 in ("export", "local", "readonly", "declare", "typeset") else 0
        assign_toks = [t for t in toks[start_i:] if not (start_i and t.startswith("-"))]
        if assign_toks and all("=" in t and t.split("=", 1)[0].isidentifier() for t in assign_toks):
            for t in assign_toks:
                k, v = t.split("=", 1)
                vars_map[k] = v
    return "".join(out), vars_map


def _ptu_expand_sh_pos_args(inner_sh, pos_args):
    """Expand positional parameters (`$0`..`$9`, `$@`, `shift`, `set --`), `for` loop vars, arrays, and `var=val` assignments."""
    expanded, _vmap = _ptu_expand_sh_pos_args_with_vars(inner_sh, pos_args)
    return expanded


def _ptu_open_call_writes(code_low):
    """Return True if any `open(...)` / `.open(...)` call (even with whitespace before `(`) passes a non-read mode."""
    pos = 0
    n = len(code_low)
    _read_modes = frozenset((
        "'r'", '"r"', "'rb'", '"rb"', "'rt'", '"rt"', "'br'", '"br"', "'tr'", '"tr"', "'ru'", '"ru"',
    ))
    while True:
        idx = code_low.find("open", pos)
        if idx < 0:
            return False
        if idx > 0 and (code_low[idx - 1].isalnum() or code_low[idx - 1] == "_"):
            pos = idx + 4
            continue
        is_opensync = code_low[idx:idx + 8] == "opensync"
        lp = idx + 8 if is_opensync else idx + 4
        while lp < n and code_low[lp] in (" ", "\t", "\r", "\n"):
            lp += 1
        if lp >= n or code_low[lp] != "(":
            pos = idx + 4
            continue
        is_method = idx > 0 and code_low[idx - 1] == "."
        receiver_is_call = False
        recv_name = ""
        if is_method:
            rk = idx - 2
            while rk >= 0 and code_low[rk] in (" ", "\t"):
                rk -= 1
            receiver_is_call = rk >= 0 and code_low[rk] == ")"
            if not receiver_is_call and rk >= 0:
                rend = rk + 1
                while rk >= 0 and (code_low[rk].isalnum() or code_low[rk] == "_"):
                    rk -= 1
                recv_name = code_low[rk + 1:rend]
        _path_first_open_mods = frozenset((
            "os", "posix", "nt", "io", "codecs", "builtins", "fs", "promises", "fsp",
            "gzip", "bz2", "lzma", "tarfile", "zipfile", "webbrowser",
        ))
        is_path_first_mod = is_opensync or (recv_name in _path_first_open_mods)
        i = lp + 1
        depth = 1
        quote = ""
        args = []
        cur = []
        while i < n and depth > 0:
            ch = code_low[i]
            if quote:
                cur.append(ch)
                if ch == "\\" and i + 1 < n:
                    cur.append(code_low[i + 1])
                    i += 2
                    continue
                if ch == quote:
                    quote = ""
            elif ch in ("'", '"'):
                quote = ch
                cur.append(ch)
            elif ch in ("(", "[", "{"):
                depth += 1
                cur.append(ch)
            elif ch in (")", "]", "}"):
                depth -= 1
                if depth == 0:
                    args.append("".join(cur).strip())
                    break
                cur.append(ch)
            elif ch == "," and depth == 1:
                args.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
            i += 1
        if depth > 0 and cur:
            args.append("".join(cur).strip())
        pos_args_only = [a for a in args if a and not ("=" in a and a[0] not in ("'", '"') and a.split("=", 1)[0].strip().isidentifier())]
        # If arg 1 is a read-mode literal (e.g. `require('fs').open(p, 'r', cb)` or aliased `myio.open(p, 'r')`),
        # arg 0 is a filename (not Path.open mode), unless arg 0 itself is an explicit write-mode literal.
        arg0_looks_path_with_read_arg1 = (
            len(pos_args_only) >= 2
            and pos_args_only[1] in _read_modes
            and not (
                len(pos_args_only[0]) >= 2
                and pos_args_only[0][0] in ("'", '"')
                and pos_args_only[0][-1] == pos_args_only[0][0]
                and len(pos_args_only[0][1:-1]) <= 4
                and any(mc in pos_args_only[0][1:-1] for mc in ("w", "a", "x", "+"))
            )
        )
        for ai, a in enumerate(args):
            if not a:
                continue
            if a.startswith("*"):
                return True
            if "=" in a:
                k, v = a.split("=", 1)
                if k.strip() == "mode" and v.strip() not in _read_modes:
                    return True
            elif ai == 1:
                if a not in _read_modes:
                    return True
            elif ai == 0 and is_method and not is_path_first_mod and not arg0_looks_path_with_read_arg1:
                if a not in _read_modes:
                    return True
        pos = i + 1


def _ptu_inline_has_non_stdio_file_kw(code_low):
    pos = 0
    while True:
        idx = code_low.find("file=", pos)
        if idx < 0:
            return False
        if idx > 0 and (code_low[idx - 1].isalnum() or code_low[idx - 1] == "_"):
            pos = idx + 5
            continue
        rest = code_low[idx + 5:].lstrip(" \t")
        if not rest.startswith(("sys.stderr", "sys.stdout", "none")):
            return True
        pos = idx + 5


_PTU_STDIO_WRITERS = frozenset((
    "sys.stdout", "sys.stderr",
    "sys.stdout.buffer", "sys.stderr.buffer",
    "sys.__stdout__", "sys.__stderr__",
    "process.stdout", "process.stderr",
))


def _ptu_inline_has_non_stdio_write(code_low):
    """Return True if any `.write(...)` / `.writelines(...)` call targets a receiver other than stdio."""
    n = len(code_low)
    for meth in (".writelines", ".write"):
        mlen = len(meth)
        pos = 0
        while True:
            idx = code_low.find(meth, pos)
            if idx < 0:
                break
            after = idx + mlen
            if after < n and (code_low[after].isalnum() or code_low[after] == "_"):
                pos = after
                continue
            lp = after
            while lp < n and code_low[lp] in (" ", "\t", "\r", "\n"):
                lp += 1
            if lp >= n or code_low[lp] != "(":
                pos = after
                continue
            rk = idx - 1
            while rk >= 0 and code_low[rk] in (" ", "\t"):
                rk -= 1
            rend = rk + 1
            while rk >= 0 and (code_low[rk].isalnum() or code_low[rk] in ("_", ".")):
                rk -= 1
            recv = code_low[rk + 1:rend]
            if recv not in _PTU_STDIO_WRITERS:
                return True
            pos = lp + 1
    return False


def _ptu_inline_has_path_replace(code_low):
    """Return True if `.replace(...)` looks like `os.replace(...)` or 1-arg `Path.replace(target)` (not 2-arg `str.replace`)."""
    n = len(code_low)
    pos = 0
    while True:
        idx = code_low.find(".replace", pos)
        if idx < 0:
            return False
        after = idx + 8
        if after < n and (code_low[after].isalnum() or code_low[after] == "_"):
            pos = after
            continue
        lp = after
        while lp < n and code_low[lp] in (" ", "\t", "\r", "\n"):
            lp += 1
        if lp >= n or code_low[lp] != "(":
            pos = after
            continue
        rk = idx - 1
        while rk >= 0 and code_low[rk] in (" ", "\t"):
            rk -= 1
        rend = rk + 1
        while rk >= 0 and (code_low[rk].isalnum() or code_low[rk] == "_"):
            rk -= 1
        recv = code_low[rk + 1:rend]
        if recv in ("os", "posix", "nt"):
            return True
        i = lp + 1
        depth = 1
        quote = ""
        args = []
        cur = []
        while i < n and depth > 0:
            ch = code_low[i]
            if quote:
                cur.append(ch)
                if ch == "\\" and i + 1 < n:
                    cur.append(code_low[i + 1])
                    i += 2
                    continue
                if ch == quote:
                    quote = ""
            elif ch in ("'", '"'):
                quote = ch
                cur.append(ch)
            elif ch in ("(", "[", "{"):
                depth += 1
                cur.append(ch)
            elif ch in (")", "]", "}"):
                depth -= 1
                if depth == 0:
                    args.append("".join(cur).strip())
                    break
                cur.append(ch)
            elif ch == "," and depth == 1:
                args.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
            i += 1
        if depth > 0 and cur:
            args.append("".join(cur).strip())
        non_empty = [a for a in args if a]
        if any(a.startswith("*") for a in non_empty):
            return True
        if len(non_empty) == 1:
            a0 = non_empty[0]
            if "=" in a0 and a0[0] not in ("'", '"') and a0.split("=", 1)[0].strip().isidentifier():
                if a0.split("=", 1)[0].strip() == "target":
                    return True
            else:
                return True
        pos = i + 1


def _ptu_has_ident_call(code_low, name):
    """Return True if `name(` appears in `code_low` as a standalone identifier call (not part of a longer identifier)."""
    pos = 0
    n = len(code_low)
    nlen = len(name)
    while True:
        idx = code_low.find(name, pos)
        if idx < 0:
            return False
        if idx > 0 and (code_low[idx - 1].isalnum() or code_low[idx - 1] == "_"):
            pos = idx + nlen
            continue
        lp = idx + nlen
        while lp < n and code_low[lp] in (" ", "\t", "\r", "\n"):
            lp += 1
        if lp < n and code_low[lp] == "(":
            return True
        pos = idx + nlen


def _ptu_inline_import_mutates(code_low):
    """Detect aliased/destructured Python (`os`/`shutil`) and Node (`fs`/`fs/promises`) delete or write calls.

    Returns `'delete'`, `'write'`, or `None`.
    """
    _os_del = frozenset(("remove", "unlink", "rmdir", "removedirs"))
    _os_wr = frozenset((
        "replace", "rename", "renames", "chmod", "chown", "link", "symlink",
        "mkdir", "makedirs", "truncate", "system", "popen", "utime",
    ))
    _shutil_del = frozenset(("rmtree",))
    _shutil_wr = frozenset(("copy", "copy2", "copyfile", "copytree", "move", "chown", "make_archive", "unpack_archive"))
    # 1. Python `from os|posix|nt|shutil import ...`
    for mod, dset, wset in (
        ("os", _os_del, _os_wr),
        ("posix", _os_del, _os_wr),
        ("nt", _os_del, _os_wr),
        ("shutil", _shutil_del, _shutil_wr),
    ):
        needle = f"from {mod} import "
        pos = 0
        while True:
            idx = code_low.find(needle, pos)
            if idx < 0:
                break
            if idx > 0 and (code_low[idx - 1].isalnum() or code_low[idx - 1] == "_"):
                pos = idx + len(needle)
                continue
            end = len(code_low)
            for stop in (";", "\n"):
                si = code_low.find(stop, idx + len(needle))
                if 0 <= si < end:
                    end = si
            clause = code_low[idx + len(needle):end].strip().strip("()")
            for item in clause.split(","):
                parts = item.strip().split()
                if not parts:
                    continue
                orig = parts[0]
                alias = parts[2] if (len(parts) >= 3 and parts[1] == "as") else orig
                if orig == "*":
                    for nm in dset:
                        if _ptu_has_ident_call(code_low, nm):
                            return "delete"
                    for nm in wset:
                        if _ptu_has_ident_call(code_low, nm):
                            return "write"
                elif orig in dset and _ptu_has_ident_call(code_low, alias):
                    return "delete"
                elif orig in wset and _ptu_has_ident_call(code_low, alias):
                    return "write"
            pos = end
    # 2. Python `import os as <alias>` / `import sys, os as <alias>` / `import shutil as <alias>`
    for mod, dset, wset in (
        ("os", _os_del, _os_wr),
        ("posix", _os_del, _os_wr),
        ("nt", _os_del, _os_wr),
        ("shutil", _shutil_del, _shutil_wr),
    ):
        for prefix in (f"import {mod} as ", f", {mod} as ", f",{mod} as "):
            pos = 0
            while True:
                idx = code_low.find(prefix, pos)
                if idx < 0:
                    break
                rest = code_low[idx + len(prefix):].lstrip()
                k = 0
                while k < len(rest) and (rest[k].isalnum() or rest[k] == "_"):
                    k += 1
                al = rest[:k]
                if al:
                    for nm in dset:
                        if _ptu_has_ident_call(code_low, f"{al}.{nm}"):
                            return "delete"
                    for nm in wset:
                        if _ptu_has_ident_call(code_low, f"{al}.{nm}"):
                            return "write"
                pos = idx + len(prefix)
    # 3. Node `fs` / `fs/promises` / `node:fs` destructured imports (`const { rm, rename, truncate } = require('fs/promises')`)
    if any(m in code_low for m in ("'fs'", '"fs"', "fs/promises", "node:fs")):
        for nm in ("rm", "unlink", "rmdir", "rmsync", "unlinksync", "rmdirsync"):
            if _ptu_has_ident_call(code_low, nm):
                return "delete"
        for nm in (
            "rename", "renamesync", "truncate", "truncatesync", "cp", "cpsync",
            "chmod", "chmodsync", "chown", "chownsync", "symlink", "symlinksync",
            "link", "linksync", "mkdir", "mkdirsync", "writefile", "writefilesync",
            "appendfile", "appendfilesync", "copyfile", "copyfilesync",
        ):
            if _ptu_has_ident_call(code_low, nm):
                return "write"
    return None


def _ptu_inline_script_writes(code_low):
    """Return True if an inline python/node snippet performs file writes/truncation/renames/subprocess (not pure read-only open)."""
    if any(w in code_low for w in (
        "write_text", "write_bytes", "shutil.", "fs.write", "fs.append", "fs.rm", "fs.unlink",
        "fs.rename", "fs.copyfile", "fs.cp(", "fs.chmod", "fs.chown", "fs.symlink", "fs.link",
        "fs.mkdir", "fs.truncate", "writefile", "appendfile", "writesync", "createwritestream",
        "copyfile", "cpsync", ".cp(", "renamesync", "truncatesync", "chmodsync", "chownsync",
        "mkdirsync", "symlinksync", "linksync", ".truncate(", ".chmod(", ".chown(",
        ".symlink(", ".link(",
        "json.dump(", "os.replace", "os.rename", "os.chmod", "os.chown", "os.symlink", "os.link",
        "os.makedirs", "os.mkdir", ".mkdir(", ".touch(", ".rename(",
        "os.system", "os.popen", "subprocess.", "child_process", "execsync(", "spawnsync(",
        "exec(", "eval(",
    )):
        return True
    if _ptu_inline_import_mutates(code_low) is not None:
        return True
    if ".write" in code_low and _ptu_inline_has_non_stdio_write(code_low):
        return True
    if ".replace" in code_low and _ptu_inline_has_path_replace(code_low):
        return True
    if "file=" in code_low and _ptu_inline_has_non_stdio_file_kw(code_low):
        return True
    if "open" in code_low and _ptu_open_call_writes(code_low):
        return True
    return False


def _ptu_norm_shell_cmd(cmd_str, lower=True):
    """Normalize path backslashes into `/` (optionally lowercasing) without corrupting `\\\\"` or Windows trailing `\\"` quotes."""
    raw = (cmd_str or "")
    raw_s = raw.lower() if lower else raw
    if "\\" not in raw_s:
        return raw_s
    out = []
    i = 0
    n = len(raw_s)
    quote = ""
    had_path_bs_in_dq = False
    esc_dq_depth = 0
    while i < n:
        ch = raw_s[i]
        if quote == "'":
            if ch == "\\" and i + 1 < n and raw_s[i + 1] == "\\":
                out.append("//")
                i += 2
                continue
            if ch == "\\" and i + 1 < n and raw_s[i + 1] not in ("'", '"'):
                out.append("/")
                i += 1
                continue
            if ch == "'":
                quote = ""
            out.append(ch)
            i += 1
        elif quote == '"':
            if ch == "\\" and i + 1 < n:
                nxt = raw_s[i + 1]
                if nxt == "\\":
                    # Escaped backslash inside double quotes must NOT leave a dangling `\` before a closing quote!
                    out.append("//")
                    i += 2
                    continue
                if nxt == '"':
                    nxt2 = raw_s[i + 2] if i + 2 < n else ""
                    prev_is_path_ch = i > 0 and (raw_s[i - 1].isalnum() or raw_s[i - 1] in ("_", ".", "-", ":"))
                    if esc_dq_depth == 0 and had_path_bs_in_dq and prev_is_path_ch and nxt2 in ("", " ", "\t", "\r", "\n", ";", "|", "&", ">", "<", ")"):
                        has_later_esc_dq = False
                        k = i + 2
                        while k < n:
                            ck = raw_s[k]
                            if ck == "\\" and k + 1 < n:
                                if raw_s[k + 1] == '"':
                                    has_later_esc_dq = True
                                    break
                                k += 2
                                continue
                            if ck == '"':
                                break
                            k += 1
                        if not has_later_esc_dq:
                            # Windows trailing directory backslash before closing quote (e.g. "C:\Atlas\brain\_atlas\")
                            out.append('/"')
                            quote = ""
                            had_path_bs_in_dq = False
                            i += 2
                            continue
                    esc_dq_depth = 0 if esc_dq_depth else 1
                    out.append('\\"')
                    i += 2
                    continue
                if nxt == "'":
                    out.append("\\'")
                    i += 2
                    continue
                out.append("/")
                had_path_bs_in_dq = True
                i += 1
                continue
            if ch == '"':
                quote = ""
                had_path_bs_in_dq = False
                esc_dq_depth = 0
            out.append(ch)
            i += 1
        else:
            if ch == "\\" and i + 1 < n:
                nxt = raw_s[i + 1]
                if nxt == "\\":
                    out.append("//")
                    i += 2
                    continue
                if nxt in ('"', "'"):
                    out.append(ch)
                    out.append(nxt)
                    i += 2
                    continue
                out.append("/")
                i += 1
                continue
            if ch in ("'", '"'):
                quote = ch
                had_path_bs_in_dq = False
                esc_dq_depth = 0
            out.append(ch)
            i += 1
    return "".join(out)


def _ptu_unwrap_prog_with_env(toks):
    """Strip leading env assignments, shell control-flow prefixes, and wrapper commands, returning `(prog, args, inline_env)`."""
    idx = 0
    n = len(toks)
    inline_env = {}
    _shell_prefixes = frozenset(("if", "then", "do", "else", "elif", "while", "until", "!", "{"))
    _wrappers = frozenset(("sudo", "env", "command", "nohup", "nice", "time"))
    _opt_takes_arg = {
        "sudo": frozenset(("-u", "-g", "-c", "-p", "-t", "-r", "-h")),
        "env": frozenset(("-u", "-c", "--chdir", "--unset")),
        "nice": frozenset(("-n",)),
    }
    while idx < n:
        while idx < n and "=" in toks[idx] and not toks[idx].startswith(("-", "/")):
            k, v = toks[idx].split("=", 1)
            if k.isidentifier():
                inline_env[k] = v
            idx += 1
        if idx >= n:
            break
        raw_base = toks[idx].rsplit("/", 1)[-1]
        base = raw_base.lower()
        if base.endswith(".exe"):
            base = base[:-4]
        if base in _shell_prefixes:
            idx += 1
            continue
        if base not in _wrappers:
            break
        idx += 1
        takes_val = _opt_takes_arg.get(base, frozenset())
        while idx < n:
            t = toks[idx]
            t_low = t.lower()
            if t == "--":
                idx += 1
                break
            if base == "env" and "=" in t and not t.startswith(("-", "/")):
                k, v = t.split("=", 1)
                if k.isidentifier():
                    inline_env[k] = v
                idx += 1
                continue
            if t.startswith("-"):
                idx += 2 if (t_low in takes_val and idx + 1 < n) else 1
                continue
            break
    if idx >= n:
        return "", [], inline_env
    prog = toks[idx].rsplit("/", 1)[-1].lower()
    if prog.endswith(".exe"):
        prog = prog[:-4]
    return prog, toks[idx + 1:], inline_env


def _ptu_unwrap_prog(toks):
    """Strip leading env assignments, shell control-flow prefixes, and wrapper commands (`sudo`, `env`, `command`, `nohup`, `nice`, `time`)."""
    prog, args, _env = _ptu_unwrap_prog_with_env(toks)
    return prog, args


def _ptu_last_positional_arg(args_orig, val_flags=()):
    """Return the last non-flag positional operand (handles GNU trailing flags like `cp src dst -f`)."""
    pos = []
    i = 0
    n = len(args_orig)
    after_dd = False
    while i < n:
        a = args_orig[i]
        if after_dd:
            pos.append(a)
            i += 1
            continue
        if a == "--":
            after_dd = True
            i += 1
            continue
        if a.startswith("-") and a != "-":
            if a in val_flags or a.lower() in val_flags:
                i += 2
                continue
            i += 1
            continue
        pos.append(a)
        i += 1
    return pos[-1] if pos else ""


def _ptu_sed_writes_protected_atlas(args_orig):
    """Return True if any `sed` script expression uses a `w <file>` write command targeting a protected `_atlas` path."""
    scripts = []
    has_script_flag = False
    i = 0
    n = len(args_orig)
    pos_args = []
    while i < n:
        a = args_orig[i]
        if a == "--":
            pos_args.extend(args_orig[i + 1:])
            break
        if a in ("-e", "--expression") and i + 1 < n:
            scripts.append(args_orig[i + 1])
            has_script_flag = True
            i += 2
            continue
        if a.startswith("--expression="):
            scripts.append(a.split("=", 1)[1])
            has_script_flag = True
            i += 1
            continue
        if a.startswith("-e") and len(a) > 2:
            scripts.append(a[2:])
            has_script_flag = True
            i += 1
            continue
        if a in ("-f", "--file") and i + 1 < n:
            has_script_flag = True
            i += 2
            continue
        if a.startswith("--file=") or (a.startswith("-f") and len(a) > 2):
            has_script_flag = True
            i += 1
            continue
        if a.startswith("-"):
            i += 1
            continue
        pos_args.append(a)
        i += 1
    if not has_script_flag and pos_args:
        scripts.append(pos_args[0])
    for sc in scripts:
        if not _ptu_has_protected_atlas_seg(sc.lower()):
            continue
        for piece in sc.replace("\n", ";").split(";"):
            p = piece.strip()
            if not p:
                continue
            # Direct `w <file>` (with optional address prefix like `1,5w file` or `$ w file`)
            j = 0
            pn = len(p)
            while j < pn and p[j] in "0123456789$,! \t+-~":
                j += 1
            if j < pn and p[j] == "/":
                j += 1
                while j < pn and p[j] != "/":
                    if p[j] == "\\" and j + 1 < pn:
                        j += 2
                        continue
                    j += 1
                if j < pn:
                    j += 1
                while j < pn and p[j] in " \t!":
                    j += 1
            rest = p[j:]
            if rest.startswith("w") and len(rest) >= 2 and rest[1] in (" ", "\t"):
                if _ptu_has_protected_atlas_seg(rest[2:].strip().lower()):
                    return True
            # Substitution `s<d>pat<d>rep<d>[flags]w <file>`
            if rest.startswith("s") and len(rest) >= 5:
                delim = rest[1]
                k = 2
                seps = 0
                while k < len(rest) and seps < 2:
                    if rest[k] == "\\" and k + 1 < len(rest):
                        k += 2
                        continue
                    if rest[k] == delim:
                        seps += 1
                    k += 1
                if seps == 2:
                    flags_part = rest[k:]
                    wi = flags_part.find("w")
                    if wi >= 0 and wi + 1 < len(flags_part) and flags_part[wi + 1] in (" ", "\t"):
                        if _ptu_has_protected_atlas_seg(flags_part[wi + 2:].strip().lower()):
                            return True
    return False


def _ptu_check_inline_script_body(prog, code_str, full_sub_low):
    """Check an inline/heredoc/piped script body for Charter §4 and Charter §2 violations."""
    code_low = (code_str or "").lower()
    if not code_low.strip():
        return None
    if _ptu_has_cred_ref(code_low):
        return ("Charter §4 Guard: Direct shell access to brain/_secrets/ or OS/browser credential "
                "stores is blocked. Use sanctioned Atlas CLI commands instead.")
    if not (_ptu_has_seg(code_low, "_atlas") or _ptu_has_seg(full_sub_low, "_atlas")):
        return None
    has_prot = _ptu_has_protected_atlas_seg(code_low) or _ptu_has_protected_atlas_seg(full_sub_low)
    if prog == "perl":
        if any(w in code_low for w in ("unlink", "rmdir", "rmtree")):
            return ("Charter §2 Guard: Inline perl deletion in brain/_atlas/ is blocked. "
                    "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
        if any(w in code_low for w in (
            "rename", "system", "open", "chmod", "chown", "truncate", "exec",
            "symlink", "link", "mkdir", "file::copy", "copy(", "move(",
        )) and has_prot:
            return ("Charter §2 Guard: Inline perl modification of brain/_atlas/ is blocked. "
                    "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
        return None
    imp_kind = _ptu_inline_import_mutates(code_low)
    if imp_kind == "delete" or any(w in code_low for w in (
        "unlink", "rmtree", "os.remove", "os.rmdir", "fs.rm", "fs.rmdir",
        ".rmdir(", "rmsync", "unlinksync", "rmdirsync", ".rm(",
    )):
        return ("Charter §2 Guard: Inline script deletion in brain/_atlas/ is blocked. "
                "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
    if _ptu_inline_script_writes(code_low) and has_prot:
        return ("Charter §2 Guard: Inline script write to brain/_atlas/ is blocked. "
                "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
    return None


def _ptu_sed_perl_inplace(args):
    """Return True if sed/perl args include `-i`, `--in-place`, or combined short flags containing `i` (e.g. `-pi`, `-Ei`, `-pi.bak`)."""
    i = 0
    n = len(args)
    while i < n:
        a = args[i]
        if a == "--":
            break
        if a in ("-e", "-f", "-m", "-I", "-M", "--expression", "--file"):
            i += 2
            continue
        if a == "--in-place" or a.startswith("--in-place="):
            return True
        if a.startswith("--"):
            i += 1
            continue
        if a.startswith("-") and len(a) >= 2:
            for ch in a[1:]:
                if ch in ("e", "f", "m", "I", "M"):
                    break
                if ch == "i":
                    return True
                if not ch.isalpha():
                    break
            i += 1
            continue
        break
    return False


def _ptu_has_positional_script_arg(args_orig, val_flags=()):
    """Return True if interpreter args specify a script filename (ignoring options, their values, and `-` stdin)."""
    i = 0
    n = len(args_orig)
    while i < n:
        a = args_orig[i]
        if a == "--":
            return any(x and x != "-" for x in args_orig[i + 1:])
        if a == "-":
            return False
        if a in val_flags or a.lower() in val_flags:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        return True
    return False


def _ptu_check_shell(cmd_str, _depth=0, _env_vars=None):
    raw_cmd = cmd_str or ""
    cmd_orig = _ptu_norm_shell_cmd(raw_cmd, lower=False)
    cmd_low = cmd_orig.lower()
    if not cmd_low.strip() or _depth > 3:
        return None
    cmd_has_atlas = _ptu_has_seg(cmd_low, "_atlas")
    cmd_has_cred = _ptu_has_cred_ref(cmd_low)
    tracked_vars = dict(_env_vars) if _env_vars else {}
    if (cmd_has_atlas or cmd_has_cred or tracked_vars) and ("$" in cmd_orig or "=" in cmd_orig):
        cmd_orig, tracked_vars = _ptu_expand_sh_pos_args_with_vars(cmd_orig, (), init_vars=tracked_vars)
        cmd_low = cmd_orig.lower()
        cmd_has_atlas = _ptu_has_seg(cmd_low, "_atlas")
        cmd_has_cred = _ptu_has_cred_ref(cmd_low)
    cmd_has_protected_atlas = _ptu_has_protected_atlas_seg(cmd_low)
    subs_with_seps = _ptu_split_shell_subs_with_seps(cmd_orig)
    raw_subs = _ptu_split_shell_subs_with_seps(raw_cmd) if (cmd_has_atlas or cmd_has_cred) else []
    use_raw_subs = len(raw_subs) == len(subs_with_seps)
    prev_pipe_sub = None
    prev_pipe_raw = None
    pending_heredocs = []
    si = 0
    nsubs = len(subs_with_seps)
    while si < nsubs:
        sub_orig, sep = subs_with_seps[si]
        raw_sub = raw_subs[si][0] if use_raw_subs else sub_orig
        s_orig = sub_orig.strip()
        s = s_orig.lower()
        cur_prev_pipe = prev_pipe_sub
        cur_prev_pipe_raw = prev_pipe_raw
        prev_pipe_sub = s_orig if sep == "|" else None
        prev_pipe_raw = raw_sub.strip() if sep == "|" else None
        si += 1

        def _drain_heredocs():
            nonlocal si
            while pending_heredocs:
                hd_prog, hd_delim, hd_sub_low, hd_env, hd_is_sh = pending_heredocs.pop(0)
                hd_lines = []
                while si < nsubs:
                    ln_raw = raw_subs[si][0] if use_raw_subs else subs_with_seps[si][0]
                    ln_sep = subs_with_seps[si][1]
                    si += 1
                    if ln_raw.strip() == hd_delim and ln_sep in ("", "\n"):
                        break
                    hd_lines.append(ln_raw + (ln_sep if ln_sep and ln_sep != "\n" else ""))
                hd_body = "\n".join(hd_lines)
                if hd_body.strip():
                    if hd_is_sh:
                        d = _ptu_check_shell(hd_body, _depth=_depth + 1, _env_vars=hd_env)
                    else:
                        d = _ptu_check_inline_script_body(hd_prog, hd_body, hd_sub_low)
                    if d:
                        return d
            return None

        if not s:
            if sep == "\n" and pending_heredocs:
                hd_deny = _drain_heredocs()
                if hd_deny:
                    return hd_deny
            continue
        # Recursively inspect `$(...)` and backtick command substitutions first (Charter §2 & §4)
        for inner_sub in _ptu_extract_cmd_subs(s_orig):
            sub_deny = _ptu_check_shell(inner_sub, _depth=_depth + 1, _env_vars=tracked_vars)
            if sub_deny:
                return sub_deny
        toks_orig = _ptu_tokenize_shell(s_orig)
        prog, args_orig, inline_env = _ptu_unwrap_prog_with_env(toks_orig)
        merged_env = tracked_vars
        if inline_env:
            merged_env = dict(tracked_vars)
            merged_env.update(inline_env)
        # Charter §4: credential stores & brain/_secrets/ (must run even for pure variable assignments where `prog == ""`)
        if _ptu_has_cred_ref(s):
            _git_sub = ""
            _git_unsafe_cfg = False
            if prog == "git":
                _gi = 0
                while _gi < len(args_orig):
                    gao = args_orig[_gi]
                    ga = gao.lower()
                    if gao in ("-c", "--config-env") and _gi + 1 < len(args_orig):
                        cfg_v = args_orig[_gi + 1].lower()
                        if (
                            any(k in cfg_v for k in (
                                "core.pager", "core.sshcommand", "core.fsmonitor", "core.editor",
                                "core.hookspath", "diff.external", "credential.", "alias.", "_secrets",
                            ))
                            or any(m in cfg_v for m in _PTU_CRED_MARKERS)
                        ):
                            _git_unsafe_cfg = True
                        _gi += 2
                    elif gao.startswith("-c") and len(gao) > 2:
                        cfg_v = gao[2:].lower()
                        if (
                            any(k in cfg_v for k in (
                                "core.pager", "core.sshcommand", "core.fsmonitor", "core.editor",
                                "core.hookspath", "diff.external", "credential.", "alias.", "_secrets",
                            ))
                            or any(m in cfg_v for m in _PTU_CRED_MARKERS)
                        ):
                            _git_unsafe_cfg = True
                        _gi += 1
                    elif ga.startswith("--config-env="):
                        cfg_v = ga.split("=", 1)[1]
                        if (
                            any(k in cfg_v for k in (
                                "core.pager", "core.sshcommand", "core.fsmonitor", "core.editor",
                                "core.hookspath", "diff.external", "credential.", "alias.", "_secrets",
                            ))
                            or any(m in cfg_v for m in _PTU_CRED_MARKERS)
                        ):
                            _git_unsafe_cfg = True
                        _gi += 1
                    elif ga in ("--exec-path", "--upload-pack", "--receive-pack") or ga.startswith(("--exec-path=", "--upload-pack=", "--receive-pack=")):
                        _git_unsafe_cfg = True
                        _gi += 2 if (ga in ("--exec-path", "--upload-pack", "--receive-pack") and _gi + 1 < len(args_orig)) else 1
                    elif gao == "-C" and _gi + 1 < len(args_orig):
                        if _ptu_has_cred_ref(args_orig[_gi + 1].lower()):
                            _git_unsafe_cfg = True
                        _gi += 2
                    elif gao.startswith("-C") and len(gao) > 2:
                        if _ptu_has_cred_ref(gao[2:].lower()):
                            _git_unsafe_cfg = True
                        _gi += 1
                    elif ga in ("--git-dir", "--work-tree") and _gi + 1 < len(args_orig):
                        if _ptu_has_cred_ref(args_orig[_gi + 1].lower()):
                            _git_unsafe_cfg = True
                        _gi += 2
                    elif ga.startswith(("--git-dir=", "--work-tree=")):
                        if _ptu_has_cred_ref(ga.split("=", 1)[1]):
                            _git_unsafe_cfg = True
                        _gi += 1
                    elif ga.startswith("-"):
                        _gi += 1
                    else:
                        _git_sub = ga
                        break
            if _git_unsafe_cfg or _git_sub not in ("ls-files", "check-ignore", "status"):
                return ("Charter §4 Guard: Direct shell access to brain/_secrets/ or OS/browser credential "
                        "stores is blocked. Use sanctioned Atlas CLI commands instead.")
        if not prog:
            if sep == "\n" and pending_heredocs:
                hd_deny = _drain_heredocs()
                if hd_deny:
                    return hd_deny
            continue
        args = [a.lower() for a in args_orig]
        is_sh_prog = prog in ("bash", "sh", "zsh", "dash")
        is_interp_prog = prog in ("python", "python3", "py", "node", "perl") or prog.startswith("python3.")
        # Queue heredoc (`<<EOF ... EOF`) to be read after the current line's `\n` (never skipping `&&`/`|` on the same line!)
        if (cmd_has_atlas or cmd_has_cred) and (is_sh_prog or is_interp_prog) and "<<" in s_orig:
            hd_delim = _ptu_extract_heredoc_delim(s_orig)
            if hd_delim:
                pending_heredocs.append((prog, hd_delim, s, merged_env, is_sh_prog))
        # Here-string (`<<< '...'`) fed into a shell or script interpreter
        if (cmd_has_atlas or cmd_has_cred) and (is_sh_prog or is_interp_prog) and "<<<" in s_orig:
            hs_body = _ptu_extract_herestring(raw_sub.strip() if use_raw_subs else s_orig)
            if hs_body:
                if is_sh_prog:
                    nested_deny = _ptu_check_shell(hs_body, _depth=_depth + 1, _env_vars=merged_env)
                else:
                    nested_deny = _ptu_check_inline_script_body(prog, hs_body, s)
                if nested_deny:
                    return nested_deny
        # Piped `echo`/`printf` feeding code directly into `bash`/`sh`/`python3`/`node`/`perl`
        if cur_prev_pipe and (cmd_has_atlas or cmd_has_cred) and (is_sh_prog or is_interp_prog):
            u_toks = _ptu_tokenize_shell(cur_prev_pipe_raw or cur_prev_pipe)
            u_prog, u_args = _ptu_unwrap_prog(u_toks)
            if u_prog in ("echo", "printf") and u_args:
                ui = 0
                if u_prog == "echo":
                    while ui < len(u_args) and u_args[ui].startswith("-") and len(u_args[ui]) >= 2 and all(c in "neE" for c in u_args[ui][1:]):
                        ui += 1
                piped_src = " ".join(u_args[ui:])
                if u_prog == "printf" or (u_prog == "echo" and any("e" in fl for fl in u_args[:ui])):
                    piped_src = piped_src.replace("\\n", "\n").replace("\\t", "\t")
                if piped_src.strip():
                    if is_sh_prog and _ptu_extract_sh_c(args_orig)[0] is None:
                        nested_deny = _ptu_check_shell(piped_src, _depth=_depth + 1, _env_vars=merged_env)
                        if nested_deny:
                            return nested_deny
                    elif is_interp_prog:
                        has_inline_or_file = False
                        if prog == "perl":
                            has_inline_or_file = (
                                _ptu_extract_perl_inline_code(args_orig) is not None
                                or _ptu_has_positional_script_arg(args_orig, ("-I", "-M", "-m", "-x", "-C"))
                            )
                        elif prog == "node":
                            _nvf = ("-r", "--require", "-C", "--conditions", "--input-type", "--import", "--loader", "--env-file", "--experimental-loader")
                            has_inline_or_file = (
                                _ptu_extract_inline_code_with_rest(args_orig, "ep", long_flags=("--eval", "--print"), val_flags=_nvf)[0] is not None
                                or _ptu_has_positional_script_arg(args_orig, _nvf)
                            )
                        else:
                            _pvf = ("-W", "-X", "--check-hash-based-pycs")
                            has_inline_or_file = (
                                _ptu_extract_inline_code_with_rest(args_orig, "c", val_flags=_pvf)[0] is not None
                                or _ptu_has_positional_script_arg(args_orig, _pvf)
                            )
                        if not has_inline_or_file:
                            nested_deny = _ptu_check_inline_script_body(prog, piped_src, s)
                            if nested_deny:
                                return nested_deny
        # Nested POSIX shell `-c` and shell `eval` (run even when target path comes from tracked/exported/inline env vars)
        if is_sh_prog and (cmd_has_atlas or cmd_has_cred or merged_env):
            inner_sh, sh_pos_args = _ptu_extract_sh_c(args_orig)
            if inner_sh:
                if sh_pos_args or merged_env:
                    inner_sh, _ = _ptu_expand_sh_pos_args_with_vars(inner_sh, sh_pos_args, init_vars=merged_env)
                nested_deny = _ptu_check_shell(inner_sh, _depth=_depth + 1, _env_vars=merged_env)
                if nested_deny:
                    return nested_deny
        if prog == "eval" and args_orig and (cmd_has_atlas or cmd_has_cred or merged_env):
            eval_body = " ".join(args_orig)
            if merged_env and "$" in eval_body:
                eval_body, _ = _ptu_expand_sh_pos_args_with_vars(eval_body, (), init_vars=merged_env)
            nested_deny = _ptu_check_shell(eval_body, _depth=_depth + 1, _env_vars=merged_env)
            if nested_deny:
                return nested_deny
        # Piped `xargs` mutating `_atlas` paths passed from upstream command (e.g. `echo brain/_atlas/VERSION | xargs rm`)
        if prog == "xargs" and cmd_has_atlas:
            _xi = 0
            _x_val_opts = frozenset(("-i", "-l", "-n", "-p", "-s", "-d", "-e", "-a"))
            while _xi < len(args):
                xa = args[_xi]
                if xa == "--":
                    _xi += 1
                    break
                if xa.startswith("-"):
                    _xi += 2 if (xa in _x_val_opts and _xi + 1 < len(args)) else 1
                    continue
                break
            x_prog = args[_xi].rsplit("/", 1)[-1] if _xi < len(args) else ""
            if x_prog.endswith(".exe"):
                x_prog = x_prog[:-4]
            if x_prog in ("rm", "rmdir", "mv", "truncate", "dd", "chmod", "chown", "install", "patch",
                          "del", "erase", "remove-item", "move-item", "clear-content", "sh", "bash", "zsh", "dash"):
                return ("Charter §2 Guard: Direct modification of brain/_atlas/ via xargs is blocked. "
                        "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
            if cmd_has_protected_atlas and x_prog in ("tee", "touch", "cp", "ln", "sed", "perl", "set-content", "out-file"):
                return ("Charter §2 Guard: Direct modification of brain/_atlas/ via xargs is blocked. "
                        "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
        # Charter §2: shell writes/deletions inside brain/_atlas/ (read, atlas.py CLI, and
        # non-destructive writes to `_atlas/memory/` & non-journal/non-backup `_atlas/migrations/` remain allowed)
        if _ptu_has_seg(s, "_atlas"):
            for rt in _ptu_unquoted_redir_targets(s):
                if _ptu_has_protected_atlas_seg(rt):
                    return ("Charter §2 Guard: Direct shell write to brain/_atlas/ is blocked. "
                            "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
            if prog in ("rm", "rmdir", "mv", "truncate", "dd", "chmod", "chown", "install", "patch",
                        "del", "erase", "rd", "ren", "rename", "move",
                        "remove-item", "ri", "move-item", "mi", "rename-item", "clear-content", "clc"):
                if any(_ptu_has_seg(a, "_atlas") for a in args):
                    return ("Charter §2 Guard: Direct modification of brain/_atlas/ is blocked. "
                            "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
            if prog in ("touch", "tee", "set-content", "sc", "add-content", "ac", "out-file", "new-item", "ni"):
                if any(_ptu_has_protected_atlas_seg(a) for a in args):
                    return ("Charter §2 Guard: Direct modification of brain/_atlas/ is blocked. "
                            "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
            if prog in ("ln", "cp", "copy", "copy-item", "cpi") and len(args) >= 2:
                _cp_val_flags = frozenset(("-t", "--target-directory", "-S", "--suffix", "-destination", "--preserve", "--reflink"))
                last_pos = _ptu_last_positional_arg(args_orig, val_flags=_cp_val_flags).lower()
                dst_cands = [last_pos] if last_pos else [args[-1]]
                for ai, a in enumerate(args):
                    if a in ("-t", "--target-directory", "-destination") and ai + 1 < len(args):
                        dst_cands.append(args[ai + 1])
                    elif a.startswith("-t") and len(a) > 2:
                        dst_cands.append(a[2:])
                    elif a.startswith("--target-directory="):
                        dst_cands.append(a.split("=", 1)[1])
                if prog == "ln" and any(_ptu_has_seg(dc, "_atlas") for dc in dst_cands):
                    return ("Charter §2 Guard: Linking into brain/_atlas/ is blocked. "
                            "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
                if prog != "ln" and any(_ptu_has_protected_atlas_seg(dc) for dc in dst_cands):
                    return ("Charter §2 Guard: Copying into brain/_atlas/ is blocked. "
                            "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
            if prog == "find" and any(a in ("-delete", "-exec", "-execdir", "-ok", "-okdir") for a in args):
                return ("Charter §2 Guard: Direct modification of brain/_atlas/ via find is blocked. "
                        "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
            if prog == "rsync" and len(args) >= 2:
                _rs_val_flags = frozenset(("-e", "--rsh", "--exclude", "--include", "--filter", "--log-file", "--backup-dir", "--suffix", "--compare-dest", "--copy-dest", "--link-dest"))
                rs_dst = _ptu_last_positional_arg(args_orig, val_flags=_rs_val_flags).lower() or args[-1]
                if _ptu_has_protected_atlas_seg(rs_dst):
                    return ("Charter §2 Guard: Copying into brain/_atlas/ via rsync is blocked. "
                            "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
            if prog == "tar":
                _tar_create = False
                _tar_extract = False
                _tar_mutate_archive = False
                _tar_list = False
                _dest_dirs = []
                _arch_files = []
                _non_flag_args = []
                ai = 0
                while ai < len(args_orig):
                    ao = args_orig[ai]
                    if ao == "--":
                        _non_flag_args.extend(args_orig[ai + 1:])
                        break
                    if ao in ("-C", "--directory", "--one-top-level") and ai + 1 < len(args_orig):
                        if ao == "--one-top-level" and args_orig[ai + 1].startswith("-"):
                            ai += 1
                            continue
                        _dest_dirs.append(args_orig[ai + 1])
                        ai += 2
                        continue
                    if ao.startswith(("--directory=", "--one-top-level=")):
                        _dest_dirs.append(ao.split("=", 1)[1])
                        ai += 1
                        continue
                    if ao.startswith("-C") and len(ao) > 2:
                        _dest_dirs.append(ao[2:])
                        ai += 1
                        continue
                    if ao in ("-f", "--file") and ai + 1 < len(args_orig):
                        _arch_files.append(args_orig[ai + 1])
                        ai += 2
                        continue
                    if ao.startswith("--file="):
                        _arch_files.append(ao.split("=", 1)[1])
                        ai += 1
                        continue
                    if ao.startswith("-f") and len(ao) > 2:
                        _arch_files.append(ao[2:])
                        ai += 1
                        continue
                    if ao == "--create":
                        _tar_create = True
                        ai += 1
                        continue
                    if ao in ("--extract", "--get"):
                        _tar_extract = True
                        ai += 1
                        continue
                    if ao == "--list":
                        _tar_list = True
                        ai += 1
                        continue
                    if ao in ("--append", "--update", "--delete"):
                        _tar_mutate_archive = True
                        ai += 1
                        continue
                    if ao.startswith("-") and not ao.startswith("--") and len(ao) >= 2:
                        flags = ao[1:]
                        if "c" in flags:
                            _tar_create = True
                        if "x" in flags:
                            _tar_extract = True
                        if "t" in flags:
                            _tar_list = True
                        if "r" in flags or "u" in flags:
                            _tar_mutate_archive = True
                        fi = 0
                        skip_next = 0
                        while fi < len(flags):
                            fc = flags[fi]
                            if fc == "C":
                                if fi + 1 < len(flags) and flags[fi + 1:] != "f":
                                    _dest_dirs.append(flags[fi + 1:])
                                    break
                                if ai + 1 + skip_next < len(args_orig):
                                    _dest_dirs.append(args_orig[ai + 1 + skip_next])
                                    skip_next += 1
                            elif fc == "f":
                                if fi + 1 < len(flags) and flags[fi + 1:] != "C":
                                    _arch_files.append(flags[fi + 1:])
                                    break
                                if ai + 1 + skip_next < len(args_orig):
                                    _arch_files.append(args_orig[ai + 1 + skip_next])
                                    skip_next += 1
                            fi += 1
                        ai += 1 + skip_next
                        continue
                    if ao.startswith("--"):
                        ai += 1
                        continue
                    if ai == 0 and not _tar_create and not _tar_extract and not _tar_list and "/" not in ao and all(c in "cxturvzjJpfCh" for c in ao):
                        if "c" in ao:
                            _tar_create = True
                        if "x" in ao:
                            _tar_extract = True
                        if "t" in ao:
                            _tar_list = True
                        if "r" in ao or "u" in ao:
                            _tar_mutate_archive = True
                        skip_next = 0
                        for fc in ao:
                            if fc == "C" and ai + 1 + skip_next < len(args_orig):
                                _dest_dirs.append(args_orig[ai + 1 + skip_next])
                                skip_next += 1
                            elif fc == "f" and ai + 1 + skip_next < len(args_orig):
                                _arch_files.append(args_orig[ai + 1 + skip_next])
                                skip_next += 1
                        ai += 1 + skip_next
                        continue
                    _non_flag_args.append(ao)
                    ai += 1
                if (_tar_create or _tar_mutate_archive) and any(_ptu_has_protected_atlas_seg(f.lower()) for f in _arch_files):
                    return ("Charter §2 Guard: Writing archive into brain/_atlas/ is blocked. "
                            "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
                if (not _tar_create and not _tar_list) or _tar_extract:
                    if any(_ptu_has_protected_atlas_seg(d.lower()) for d in _dest_dirs):
                        return ("Charter §2 Guard: Extracting archive into brain/_atlas/ is blocked. "
                                "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
                if _tar_extract and any(_ptu_has_protected_atlas_seg(a.lower()) for a in _non_flag_args):
                    return ("Charter §2 Guard: Extracting archive into brain/_atlas/ is blocked. "
                            "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
            if prog == "unzip":
                _dest_dirs = []
                _uz_readonly = False
                _uz_pos = []
                ai = 0
                while ai < len(args_orig):
                    ao = args_orig[ai]
                    if ao == "-d" and ai + 1 < len(args_orig):
                        _dest_dirs.append(args_orig[ai + 1])
                        ai += 2
                        continue
                    if ao.startswith("-d") and len(ao) > 2:
                        _dest_dirs.append(ao[2:])
                        ai += 1
                        continue
                    if ao.startswith("-") and not ao.startswith("--") and len(ao) >= 2:
                        if any(c in "lptzvZ" for c in ao[1:]):
                            _uz_readonly = True
                        ai += 1
                        continue
                    if ao.startswith("--"):
                        ai += 1
                        continue
                    _uz_pos.append(ao)
                    ai += 1
                if any(_ptu_has_protected_atlas_seg(d.lower()) for d in _dest_dirs) or (
                    not _uz_readonly and any(_ptu_has_protected_atlas_seg(m.lower()) for m in _uz_pos[1:])
                ):
                    return ("Charter §2 Guard: Extracting archive into brain/_atlas/ is blocked. "
                            "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
            if prog in ("curl", "wget"):
                _dl_out = []
                ai = 0
                while ai < len(args_orig):
                    ao = args_orig[ai]
                    al = ao.lower()
                    if prog == "curl":
                        if ao in ("-o", "--output", "--output-dir") and ai + 1 < len(args_orig):
                            _dl_out.append(args_orig[ai + 1])
                            ai += 2
                            continue
                        if al.startswith(("--output=", "--output-dir=")):
                            _dl_out.append(ao.split("=", 1)[1])
                            ai += 1
                            continue
                        if ao.startswith("-o") and len(ao) > 2:
                            _dl_out.append(ao[2:])
                            ai += 1
                            continue
                        if ao.startswith("-") and not ao.startswith("--") and len(ao) > 2 and "o" in ao[1:]:
                            oi = ao.find("o", 1)
                            prefix_f = ao[1:oi]
                            if prefix_f.isalpha() and not any(c in "HduAebcFTXmwKE" for c in prefix_f):
                                if oi == len(ao) - 1 and ai + 1 < len(args_orig):
                                    _dl_out.append(args_orig[ai + 1])
                                    ai += 2
                                    continue
                                if oi < len(ao) - 1:
                                    _dl_out.append(ao[oi + 1:])
                                    ai += 1
                                    continue
                    else:
                        if ao in ("-O", "-P", "--output-document", "--directory-prefix") and ai + 1 < len(args_orig):
                            _dl_out.append(args_orig[ai + 1])
                            ai += 2
                            continue
                        if al.startswith(("--output-document=", "--directory-prefix=")):
                            _dl_out.append(ao.split("=", 1)[1])
                            ai += 1
                            continue
                        if (ao.startswith("-O") or ao.startswith("-P")) and len(ao) > 2:
                            _dl_out.append(ao[2:])
                            ai += 1
                            continue
                        if ao.startswith("-") and not ao.startswith("--") and len(ao) > 2:
                            matched_w = False
                            for fi, ch in enumerate(ao[1:]):
                                if ch in "eUiaoBQtTwl":
                                    break
                                if ch in ("O", "P"):
                                    rest_w = ao[fi + 2:]
                                    if rest_w:
                                        _dl_out.append(rest_w)
                                        ai += 1
                                    elif ai + 1 < len(args_orig):
                                        _dl_out.append(args_orig[ai + 1])
                                        ai += 2
                                    else:
                                        ai += 1
                                    matched_w = True
                                    break
                            if matched_w:
                                continue
                    ai += 1
                if any(_ptu_has_protected_atlas_seg(d.lower()) for d in _dl_out):
                    return ("Charter §2 Guard: Downloading directly into brain/_atlas/ is blocked. "
                            "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
            if prog == "git":
                _gi = 0
                _g_sub = ""
                _g_dirs = []
                while _gi < len(args_orig):
                    gao = args_orig[_gi]
                    ga = gao.lower()
                    if gao == "-C" and _gi + 1 < len(args_orig):
                        _g_dirs.append(args_orig[_gi + 1].lower())
                        _gi += 2
                    elif gao.startswith("-C") and len(gao) > 2:
                        _g_dirs.append(gao[2:].lower())
                        _gi += 1
                    elif ga == "--work-tree" and _gi + 1 < len(args_orig):
                        _g_dirs.append(args_orig[_gi + 1].lower())
                        _gi += 2
                    elif ga.startswith("--work-tree="):
                        _g_dirs.append(ga.split("=", 1)[1])
                        _gi += 1
                    elif ga in ("-c", "--git-dir", "--config-env") and _gi + 1 < len(args_orig):
                        _gi += 2
                    elif ga.startswith("-"):
                        _gi += 1
                    else:
                        _g_sub = ga
                        break
                _g_rest = args[_gi + 1:]
                _g_targets = _g_rest + _g_dirs
                if _g_sub in ("rm", "mv", "clean") and any(_ptu_has_seg(a, "_atlas") for a in _g_targets):
                    return ("Charter §2 Guard: Modifying brain/_atlas/ via git is blocked. "
                            "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
                if _g_sub in ("checkout", "restore", "reset") and any(_ptu_has_protected_atlas_seg(a) for a in _g_targets):
                    return ("Charter §2 Guard: Overwriting brain/_atlas/ via git is blocked. "
                            "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
            if prog in ("sed", "perl") and _ptu_sed_perl_inplace(args_orig):
                if _ptu_has_protected_atlas_seg(s):
                    return ("Charter §2 Guard: In-place edit of brain/_atlas/ is blocked. "
                            "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
            if prog == "sed" and _ptu_sed_writes_protected_atlas(args_orig):
                return ("Charter §2 Guard: Writing to brain/_atlas/ via sed is blocked. "
                        "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
            if prog == "perl":
                inner_pl = _ptu_extract_perl_inline_code(args_orig)
                if inner_pl is not None:
                    pl_deny = _ptu_check_inline_script_body("perl", inner_pl, s)
                    if pl_deny:
                        return pl_deny
            if prog in ("powershell", "pwsh"):
                inner_ps = None
                for ai, a in enumerate(args):
                    if a in ("-c", "-command") and ai + 1 < len(args_orig):
                        inner_ps = " ".join(args_orig[ai + 1:])
                        break
                    if a in ("-enc", "-encodedcommand"):
                        return ("Charter §2 Guard: Encoded PowerShell command touching brain/_atlas/ is blocked. "
                                "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")
                if inner_ps:
                    nested_deny = _ptu_check_shell(inner_ps, _depth=_depth + 1, _env_vars=merged_env)
                    if nested_deny:
                        return nested_deny
            if prog == "cmd":
                inner_cmd = None
                for ai, a in enumerate(args):
                    if a in ("/c", "/k") and ai + 1 < len(args_orig):
                        inner_cmd = " ".join(args_orig[ai + 1:])
                        break
                if inner_cmd:
                    nested_deny = _ptu_check_shell(inner_cmd, _depth=_depth + 1, _env_vars=merged_env)
                    if nested_deny:
                        return nested_deny
            if prog in ("python", "python3", "py", "node") or prog.startswith("python3."):
                if prog == "node":
                    inner_code, _ic_rest = _ptu_extract_inline_code_with_rest(
                        args_orig, "ep", long_flags=("--eval", "--print"),
                        val_flags=("-r", "--require", "-C", "--conditions", "--input-type", "--import", "--loader", "--env-file", "--experimental-loader"),
                    )
                else:
                    inner_code, _ic_rest = _ptu_extract_inline_code_with_rest(
                        args_orig, "c", val_flags=("-W", "-X", "--check-hash-based-pycs"),
                    )
                if inner_code is not None:
                    ic_deny = _ptu_check_inline_script_body(prog, inner_code, s)
                    if ic_deny:
                        return ic_deny
        if sep == "\n" and pending_heredocs:
            hd_deny = _drain_heredocs()
            if hd_deny:
                return hd_deny
    return None


def check_pre_tool_use(agent, data, brain_dir=None):
    """Evaluate PreToolUse payload against Charter §2, Charter §4, and Calendar mass-deletion guards.

    Returns `None` to allow, or a short denial reason string to block. Uses only `os`/`sys`/`json`.
    """
    bdir = brain_dir or _FAST_BRAIN
    if not isinstance(data, dict):
        return None
    if agent == "antigravity":
        tc = data.get("toolCall") if isinstance(data.get("toolCall"), dict) else {}
        tool_name = str(tc.get("name") or "").strip()
        tool_args = tc.get("args")
        if isinstance(tool_args, str):
            try:
                import json as _j_arg
                tool_args = _j_arg.loads(tool_args)
            except Exception:
                tool_args = {}
        if not isinstance(tool_args, dict):
            tool_args = {}
        wpaths = data.get("workspacePaths") or []
        cwd = str(wpaths[0]) if (isinstance(wpaths, list) and wpaths) else os.getcwd()
    else:
        tool_name = str(data.get("tool_name") or "").strip()
        tool_args = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
        cwd = str(data.get("cwd") or "") or os.getcwd()

    tl = tool_name.lower()
    is_write = tl in ("write", "write_file", "write_to_file")
    is_edit = tl in ("edit", "multiedit", "edit_file", "replace_file_content", "multi_replace_file_content")
    is_read = tl in ("read", "read_file", "view_file")
    is_shell = tl in ("bash", "run_command", "run_shell_command")

    if is_shell:
        return _ptu_check_shell(str(tool_args.get("command") or tool_args.get("CommandLine") or ""))
    if not (is_write or is_edit or is_read):
        return None

    raw_p = (tool_args.get("file_path") or tool_args.get("path") or tool_args.get("Path")
             or tool_args.get("TargetFile") or tool_args.get("AbsolutePath") or "")
    if not isinstance(raw_p, str) or not raw_p.strip():
        return None
    exp_p = os.path.expanduser(raw_p.strip())
    abs_p = exp_p if os.path.isabs(exp_p) else os.path.join(cwd, exp_p)
    cands = (
        os.path.normcase(os.path.normpath(abs_p)),
        os.path.normcase(os.path.realpath(abs_p)),
    )
    brain_real = os.path.normcase(os.path.realpath(bdir))
    brain_norm = os.path.normcase(os.path.normpath(bdir))
    atlas_roots = (os.path.join(brain_real, "_atlas"), os.path.join(brain_norm, "_atlas"))
    secret_roots = (os.path.join(brain_real, "_secrets"), os.path.join(brain_norm, "_secrets"))
    cal_roots = (os.path.join(brain_real, "calendar"), os.path.join(brain_norm, "calendar"))
    home_real = os.path.normcase(os.path.realpath(os.path.expanduser("~")))
    cred_roots = tuple(os.path.join(home_real, d) for d in (".ssh", ".aws", ".gnupg", ".password-store", ".netrc"))
    browser_dbs = ("login data", "logins.json", "key4.db", "key3.db")

    for cand in cands:
        if any(_ptu_is_under(cand, sr) for sr in secret_roots):
            return ("Charter §4 Guard: Direct access to brain/_secrets/ is blocked. "
                    "Use sanctioned Atlas CLI commands (e.g. `atlas.py mail|cal|coach`) instead.")
        if any(_ptu_is_under(cand, cr) for cr in cred_roots) or os.path.basename(cand).lower() in browser_dbs:
            return "Charter §4 Guard: Direct access to OS/browser credential stores is blocked."
        if is_write or is_edit:
            for ar in atlas_roots:
                if _ptu_is_under(cand, ar):
                    rel_a = cand[len(ar) + len(os.sep):] if len(cand) > len(ar) else ""
                    if not _ptu_is_writable_atlas_rel(rel_a):
                        return ("Charter §2 Guard: Direct modification of brain/_atlas/ is blocked "
                                "(only `_atlas/memory/` and non-journal/non-backup `_atlas/migrations/` files are writable). "
                                "Propose core changes or run /atlas-update (`atlas.py core-apply`) instead.")

    is_cal_md = any(c.endswith(".md") and any(_ptu_is_under(c, cr) for cr in cal_roots) for c in cands)
    if is_cal_md and os.path.isfile(abs_p) and (is_write or is_edit):
        is_append = bool(tool_args.get("Append") or tool_args.get("append"))
        if is_write and not is_append:
            try:
                if os.path.getsize(abs_p) <= 524288:
                    with open(abs_p, encoding="utf-8", errors="replace") as fh:
                        old_txt = fh.read()
                    if "cal_mode: read-only" not in old_txt[:1500].lower():
                        new_txt = str(tool_args.get("content") or tool_args.get("Content")
                                      or tool_args.get("CodeContent") or "")
                        old_open, old_closed = _ptu_count_cal_boxes(old_txt)
                        new_open, new_closed = _ptu_count_cal_boxes(new_txt)
                        unaccounted_drop = (old_open - new_open) - max(0, new_closed - old_closed)
                        if old_open >= 2 and unaccounted_drop >= 2:
                            return (f"Calendar Guard: Overwriting {os.path.basename(abs_p)} would delete "
                                    f"{unaccounted_drop} open task(s) without marking them [x]/[-]. "
                                    "Mark tasks [x]/[-] or use `atlas.py todo done|skip|move|unschedule`.")
            except OSError:
                pass
        elif is_edit:
            try:
                if os.path.getsize(abs_p) <= 524288:
                    with open(abs_p, encoding="utf-8", errors="replace") as fh:
                        full_txt = fh.read()
                    if "cal_mode: read-only" not in full_txt[:1500].lower():
                        pairs = []
                        if isinstance(tool_args.get("Edits"), list):
                            for ed in tool_args["Edits"]:
                                if isinstance(ed, dict):
                                    pairs.append((str(ed.get("Target") or ""), str(ed.get("Replacement") or ""), True))
                        elif isinstance(tool_args.get("edits"), list):
                            for ed in tool_args["edits"]:
                                if isinstance(ed, dict):
                                    rep_all = bool(ed.get("replace_all") or tool_args.get("replace_all"))
                                    pairs.append((str(ed.get("old_string") or ""), str(ed.get("new_string") or ""), rep_all))
                        elif isinstance(tool_args.get("ReplacementChunks"), list):
                            for ch in tool_args["ReplacementChunks"]:
                                if isinstance(ch, dict):
                                    rep_all = bool(ch.get("AllowMultiple"))
                                    pairs.append((str(ch.get("TargetContent") or ""), str(ch.get("ReplacementContent") or ""), rep_all))
                        else:
                            old_s = tool_args.get("Target") or tool_args.get("TargetContent") or tool_args.get("old_string") or ""
                            new_s = tool_args.get("Replacement")
                            if new_s is None:
                                new_s = tool_args.get("ReplacementContent")
                            if new_s is None:
                                new_s = tool_args.get("new_string")
                            rep_all = (tl == "edit_file") or bool(tool_args.get("replace_all") or tool_args.get("AllowMultiple"))
                            if old_s:
                                pairs.append((str(old_s), str(new_s or ""), rep_all))
                        old_open = old_closed = new_open = new_closed = 0
                        for o_txt, n_txt, rep_all in pairs:
                            mult = max(1, full_txt.count(o_txt)) if (rep_all and o_txt) else 1
                            oo, oc = _ptu_count_cal_boxes(o_txt)
                            no, nc = _ptu_count_cal_boxes(n_txt)
                            old_open += oo * mult
                            old_closed += oc * mult
                            new_open += no * mult
                            new_closed += nc * mult
                        unaccounted_drop = (old_open - new_open) - max(0, new_closed - old_closed)
                        if old_open >= 2 and unaccounted_drop >= 2:
                            return (f"Calendar Guard: Editing {os.path.basename(abs_p)} would delete "
                                    f"{unaccounted_drop} open task(s) without marking them [x]/[-]. "
                                    "Mark tasks [x]/[-] or use `atlas.py todo done|skip|move|unschedule`.")
            except OSError:
                pass
    return None


def _fast_json_loads(s):
    """Zero-import JSON decoder using C `_json.scanstring` (saves ~4.6 ms on PreToolUse)."""
    try:
        import _json as _cj
    except ImportError:
        import json as _j
        return _j.loads(s)
    scanstr, n, ws = _cj.scanstring, len(s), " \t\r\n"

    def skip(i):
        while i < n and s[i] in ws:
            i += 1
        return i

    def parse(i):
        i = skip(i)
        if i >= n:
            raise ValueError("Unexpected end of JSON")
        ch = s[i]
        if ch == '"':
            return scanstr(s, i + 1, True)
        if ch == "{":
            obj, i = {}, skip(i + 1)
            if i < n and s[i] == "}":
                return obj, i + 1
            while True:
                i = skip(i)
                if i >= n or s[i] != '"':
                    raise ValueError("Expected object key")
                k, i = scanstr(s, i + 1, True)
                i = skip(i)
                if i >= n or s[i] != ":":
                    raise ValueError("Expected ':'")
                v, i = parse(i + 1)
                obj[k] = v
                i = skip(i)
                if i < n and s[i] == ",":
                    i += 1
                    continue
                if i < n and s[i] == "}":
                    return obj, i + 1
                raise ValueError("Expected ',' or '}'")
        if ch == "[":
            arr, i = [], skip(i + 1)
            if i < n and s[i] == "]":
                return arr, i + 1
            while True:
                v, i = parse(i)
                arr.append(v)
                i = skip(i)
                if i < n and s[i] == ",":
                    i += 1
                    continue
                if i < n and s[i] == "]":
                    return arr, i + 1
                raise ValueError("Expected ',' or ']'")
        if ch == "t" and s.startswith("true", i):
            return True, i + 4
        if ch == "f" and s.startswith("false", i):
            return False, i + 5
        if ch == "n" and s.startswith("null", i):
            return None, i + 4
        if ch == "-" or ("0" <= ch <= "9"):
            j = i + (1 if ch == "-" else 0)
            while j < n and s[j] in "0123456789.eE+-":
                j += 1
            tok = s[i:j]
            return (float(tok) if ("." in tok or "e" in tok or "E" in tok) else int(tok)), j
        raise ValueError(f"Invalid JSON at {i}")

    val, end = parse(0)
    if skip(end) != n:
        raise ValueError("Trailing data in JSON")
    return val


def _emit_pre_tool_use(agent, reason):
    if not reason:
        sys.stdout.write('{"decision": "allow"}' if agent == "antigravity" else "{}")
        return
    try:
        import _json as _cj
        enc = getattr(_cj, "encode_basestring_ascii", None)
        if enc is not None:
            q = enc(str(reason))
        else:
            import json as _j
            q = _j.dumps(str(reason), ensure_ascii=True)
    except ImportError:
        import json as _j
        q = _j.dumps(str(reason), ensure_ascii=True)
    if agent == "antigravity":
        sys.stdout.write('{"decision": "deny", "reason": ' + q + "}")
    else:
        sys.stdout.write(
            '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", '
            '"permissionDecisionReason": ' + q + "}}"
        )


def _run_pre_tool_use_cli(agent):
    probe_mode = bool(os.environ.get("ATLAS_PROBE"))
    try:
        if sys.stdin.isatty():
            raw = ""
        else:
            buf = getattr(sys.stdin, "buffer", None)
            raw = buf.read().decode("utf-8", errors="replace") if buf is not None else sys.stdin.read()
        data = _fast_json_loads(raw or "{}")
        if not isinstance(data, dict):
            raise ValueError("PreToolUse payload must be a JSON object")
        reason = check_pre_tool_use(agent, data, _FAST_BRAIN)
        _emit_pre_tool_use(agent, reason)
        return 0
    except Exception as exc:
        if probe_mode:
            sys.stderr.write(f"pre_tool_use error: {exc}\n")
            return 1
        try:
            _emit_pre_tool_use(agent, None)
        except Exception:
            pass
        return 0


# Ultra-fast early exit (< 25 ms) BEFORE heavy stdlib & `atlas_lib` imports on `pre_tool_use`,
# burst Antigravity `SessionStart` warmups within cooldown, and non-first/worker/wakeup `PreInvocation` calls.
if __name__ == "__main__" and len(sys.argv) >= 3 and sys.argv[2] == "pre_tool_use":
    if sys.argv[1] in ("claude", "antigravity"):
        sys.exit(_run_pre_tool_use_cli(sys.argv[1]))

if (
    __name__ == "__main__"
    and not os.environ.get("ATLAS_PROBE")
    and len(sys.argv) >= 3
    and sys.argv[1] == "antigravity"
    and sys.argv[2] == "session"
):
    try:
        import time as _t_fast
        _wstamp = os.path.join(_FAST_BRAIN, "_atlas", "cache", "warmup.stamp")
        _wage = _t_fast.time() - os.path.getmtime(_wstamp)
        if 0.0 <= _wage < _WARMUP_COOLDOWN_S:
            sys.stdout.write("{}")
            sys.exit(0)
    except OSError:
        pass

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
            if _ag_fast == "antigravity":
                _dfast = _fast_json_loads(_PRE_RAW_STDIN or "{}")
                if isinstance(_dfast, dict):
                    _PRE_PARSED_DATA = _dfast
                    _tp_fast = _dfast.get("transcriptPath") or ""
                    _PRE_TRANSCRIPT_INFO = _inspect_ag_transcript_state(_tp_fast, _FAST_BRAIN) if _tp_fast else None
                    if _should_skip_ag_prompt(_dfast, _PRE_TRANSCRIPT_INFO):
                        sys.exit(0)
                    _pfast = str(_dfast.get("lastUserInput") or "")
                    if any(m.decode("ascii") in _pfast for m in _AUTOMATED_BYTES):
                        sys.exit(0)
            elif _raw_b and any(m in _raw_b for m in _AUTOMATED_BYTES):
                _dfast = _fast_json_loads(_PRE_RAW_STDIN)
                if isinstance(_dfast, dict):
                    _PRE_PARSED_DATA = _dfast
                    if _is_native_subagent_payload(_dfast):
                        sys.exit(0)
                    _pfast = str(_dfast.get("prompt") or "")
                    if any(m.decode("ascii") in _pfast for m in _AUTOMATED_BYTES):
                        sys.exit(0)
        except Exception:
            _PRE_PARSED_DATA = None
            _PRE_TRANSCRIPT_INFO = None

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
            "deadline_days": "30", "overdue_todo_policy": "brief_propose", "require_todo_date": "false",
            "briefing_user_markdown": "false", "daily_log": "on",
            "inbox_cloud": "", "calendar_ics": "", "evening_hour": "18"}
MARKER = re.compile(r"(?mi)^[\s>*_`-]*atlas[\s*_`]*:")
MARKER_LINE = re.compile(r"(?mi)^[\s>*_`-]*atlas[\s*_`]*:(?:[*_`]+(?=\s|$))?[ \t]*(.+?)\s*$")
SIGNAL_DO_NOT_STORE = re.compile(
    r"(?i)\b(nicht\s+(?:(?:im|in|ins)\s+(?:brain|atlas|journal)\s+|(?:das|es)\s+)?(?:speichern|merken|aufnehmen|notieren|loggen|ablegen|schreiben)|"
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
    r"(?i)(^\s*(?:(?:nein|nee)\b(?!\s*[,.!?]*\s*(?:danke|passt(?:\s+(?:schon|so|alles))?|alles\s+gut|schon\s+gut|egal|kein\s+problem|brauch\w*(?:\s+(?:du|ich))?\s+nicht|lass\s+mal|muss\s+nicht|nicht\s+n[oö]tig|reicht(?:\s+(?:schon|so))?|nichts|nix)\b)|"
    r"falsch\b|"
    r"no\b(?!\s*[,.!?]*\s*(?:thanks|thank\s+you|worries|problem|need|rush|big\s+deal|issue|all\s+good|all\s+set|offense|i'?m\s+good|(?:that|it)'?s\s+fine|never\s*mind)\b)|"
    r"wrong\b)[\s,.!]|"
    r"\b(stimmt nicht|ist falsch|war falsch|nicht so|falsch verstanden|"
    r"korrigier|that'?s wrong|not like that|you misunderstood|"
    r"kannst\s+du\s+(?:[\w'-]+\s+){0,4}nicht\s+(?:(?:auch|einfach|direkt|eben)\s+)?selb(?:st|er)|"
    r"finde?\s+(?:einen|nen)\s+weg|"
    r"mach(?:e)?\s+(?:das|es)\s+(?:doch\s+)?selb(?:st|er)|"
    r"(?:nicht|statt)\s+auf\s+mich\s+(?:zu\s+)?warten|"
    r"warte\s+nicht\s+auf\s+mich|"
    r"(?:warum|wieso)\s+hast\s+du\s+(?:(?:das|es)\s+)?nicht|"
    r"h[aä]ttest\s+du\s+(?:(?:das|es|nicht)\s+){0,2}selb(?:st|er)|"
    r"can'?t\s+you\s+(?:[\w'-]+\s+){0,4}yourself|"
    r"couldn'?t\s+you\s+(?:[\w'-]+\s+){0,5}yourself|"
    r"find\s+a\s+way|"
    r"do\s+(?:it|that|this)\s+yourself|"
    r"don'?t\s+(?:wait\s+for\s+me|ask\s+me\s+to)|"
    r"why\s+didn'?t\s+you)\b)"
)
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
    "correction": "a correction or pushback: fix the page it concerns and record the reusable lesson/gotcha in howto/ or brain/skills/<name>/SKILL.md (or propose it if confirmation is needed)",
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
CLOSE_RX = re.compile(
    r"(?i)(?:^|\s)/atlas-close\b|"
    r"\b(?:atlas-close|"
    r"chat\s+(?:l[oö]schen|schlie[ßs]en)|"
    r"kann\s+der\s+chat\s+weg|"
    r"auf\s+dein\s+go|"
    r"(?:ready|safe)\s+to\s+delete(?:\s+(?:this\s+)?chat)?|"
    r"close\s+(?:this\s+)?chat)\b"
)


# ---------------------------------------------------------------- small helpers

_STATE_THREAD_LOCK = threading.RLock()
_STATE_LOCK_STATE = threading.local()
_GIT_THREAD_LOCK = threading.RLock()
_GIT_LOCK_STATE = threading.local()
_PROBE_ERRORS = []


@contextlib.contextmanager
def _git_sync_lock(blocking=False, timeout=3.0):
    """Cross-platform re-entrant advisory file lock around `brain/.git` sync operations.

    Prevents concurrent `git pull --rebase` / `git commit` / `git push` races (e.g. multiple
    Swarm workers spawning simultaneously and corrupting `.git/FETCH_HEAD` or `.git/index.lock`).
    Yields True when acquired (or on unexpected OS setup error to stay fail-open), False when
    busy and not acquired within `timeout` (or immediately when `blocking=False`).
    """
    lock_fh = None
    locked_mode = None
    lock_key = None
    acquired = False
    with _GIT_THREAD_LOCK:
        try:
            cache_dir = os.path.dirname(CACHE)
            os.makedirs(cache_dir, exist_ok=True)
            lock_path = os.path.join(cache_dir, "git_sync.lock")
            lock_key = os.path.normcase(os.path.realpath(lock_path))
            held = getattr(_GIT_LOCK_STATE, "depths", None)
            if held is None:
                held = {}
                _GIT_LOCK_STATE.depths = held
            if held.get(lock_key, 0) > 0:
                held[lock_key] += 1
                try:
                    yield True
                finally:
                    held[lock_key] -= 1
                    if held[lock_key] <= 0:
                        held.pop(lock_key, None)
                return
            lock_fh = open(lock_path, "a+b")
            deadline = time.monotonic() + (max(0.0, float(timeout)) if blocking else 0.0)
            if os.name == "nt":
                import msvcrt
                lock_fh.seek(0)
                if os.path.getsize(lock_path) == 0:
                    lock_fh.write(b"0")
                    lock_fh.flush()
                    lock_fh.seek(0)
                while True:
                    try:
                        msvcrt.locking(lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
                        locked_mode = "nt"
                        acquired = True
                        break
                    except OSError:
                        if not blocking or time.monotonic() >= deadline:
                            break
                        time.sleep(0.05)
            else:
                import fcntl
                while True:
                    try:
                        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked_mode = "posix"
                        acquired = True
                        break
                    except OSError:
                        if not blocking or time.monotonic() >= deadline:
                            break
                        time.sleep(0.05)
        except Exception:
            if lock_fh is not None:
                try:
                    lock_fh.close()
                except OSError:
                    pass
                lock_fh = None
            acquired = True
        if acquired and lock_key is not None and locked_mode is not None:
            held[lock_key] = 1
        try:
            yield acquired
        finally:
            if acquired and lock_key is not None and locked_mode is not None:
                held[lock_key] = held.get(lock_key, 1) - 1
                if held[lock_key] <= 0:
                    held.pop(lock_key, None)
            if lock_fh is not None:
                if acquired:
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


def _warmup_stamp_path():
    return os.path.join(os.path.dirname(CACHE), "warmup.stamp")


def _warmup_is_fresh():
    try:
        age = time.time() - os.path.getmtime(_warmup_stamp_path())
        return 0.0 <= age < _WARMUP_COOLDOWN_S
    except OSError:
        return False


def _touch_warmup_stamp():
    try:
        stamp = _warmup_stamp_path()
        os.makedirs(os.path.dirname(stamp), exist_ok=True)
        with open(stamp, "wb") as fh:
            fh.write(b"1")
    except OSError:
        pass


@contextlib.contextmanager
def _state_lock():
    """Cross-platform re-entrant advisory file lock around `state.json` read-modify-write (fail-open)."""
    lock_fh = None
    locked_mode = None
    lock_key = None
    with _STATE_THREAD_LOCK:
        try:
            state_dir = os.path.dirname(STATE)
            os.makedirs(state_dir, exist_ok=True)
            lock_path = os.path.join(state_dir, "state.lock")
            lock_key = os.path.normcase(os.path.realpath(lock_path))
            held = getattr(_STATE_LOCK_STATE, "depths", None)
            if held is None:
                held = {}
                _STATE_LOCK_STATE.depths = held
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
        if lock_key is not None and locked_mode is not None:
            held[lock_key] = 1
        try:
            yield
        finally:
            if lock_key is not None and locked_mode is not None:
                held[lock_key] = held.get(lock_key, 1) - 1
                if held[lock_key] <= 0:
                    held.pop(lock_key, None)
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
    return _mod("cli_core").hook_parse_error_groups(log_path or ERR_LOG, _age_days, max_age_days=max_age_days, newer_than=newer_than)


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
    return _mod("frontmatter").parse_frontmatter(text)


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

def emit_context(agent, event, text, persistent=None, user_markdown=None):
    if not text:
        return
    if agent == "claude":
        name = "SessionStart" if event == "session" else "UserPromptSubmit"
        out = {"hookSpecificOutput": {"hookEventName": name, "additionalContext": text}}
    else:
        msg_obj = {"systemMessage": text}
        if user_markdown:
            msg_obj["metadata"] = {"user_markdown": user_markdown}
        out = {"injectSteps": [{"systemMessage": msg_obj}]}
    sys.stdout.write(json.dumps(out))


def _build_user_markdown_briefing(session_str):
    """Compact user-facing Markdown card for opt-in Antigravity `briefing_user_markdown: true`."""
    raw_lines = [ln.rstrip() for ln in (session_str or "").splitlines() if ln.strip()]
    if not raw_lines:
        return ""
    body = [ln for ln in raw_lines if ln.strip() != "Atlas · ok"]
    if not body:
        return "**Atlas · ok**"
    card = "**Atlas · Briefing**\n\n" + "\n".join(body)
    return (card[:1197].rstrip() + "...") if len(card) > 1200 else card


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
    Serialized via non-blocking `_git_sync_lock` to prevent concurrent `.git/FETCH_HEAD` / `index.lock` races
    (e.g. multiple Swarm workers spawning simultaneously).
    """
    git_dir = os.path.join(BRAIN, ".git")
    if not os.path.isdir(git_dir):
        return ""
    with _git_sync_lock(blocking=False) as acquired:
        if not acquired:
            return ""
        if not _git("remote").stdout.strip():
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
    return _mod("cli_core").hook_foreign_items(BRAIN, _state(), root, user_home)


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
    """Warm up git remote & SQLite index on Antigravity `SessionStart` without burning daily state or stalling.

    Uses a non-blocking git-sync lock + 30 s cooldown stamp so simultaneous Swarm workers skip redundant
    pulls/index syncs in < 15 ms and never bloat `state.json["sessions"]` before a real user prompt.
    """
    if not PROBE and _warmup_is_fresh():
        sys.stdout.write("{}")
        return
    with _git_sync_lock(blocking=False) as acquired:
        if not acquired or (not PROBE and _warmup_is_fresh()):
            sys.stdout.write("{}")
            return
        if not PROBE:
            _touch_warmup_stamp()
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
            cur["last_hook_run"] = _now_iso()

        st_saved = update_state(_mut)
        if not PROBE:
            _sync_antigravity_router(st_saved)
            _touch_warmup_stamp()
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
        if todo_policy in ("rollover_today", "rollover_next_free") and not PROBE:
            try:
                ce_m = _mod("cal_engine")
                try:
                    rr = ce_m.rollover_overdue_todos_in_brain(BRAIN, policy=todo_policy)
                except TypeError:
                    rr = ce_m.rollover_overdue_todos_in_brain(BRAIN)
                if rr.get("moved"):
                    idx = load_index(budget=INDEX_BUDGET_S)
                    due = deadlines(idx, days=horizon_days)
                    target_lbl = today if todo_policy == "rollover_today" else "next free slot(s)"
                    parts.append(
                        f"Overdue rollover (policy={todo_policy}): moved {len(rr['moved'])} open [todo](s) to {target_lbl} "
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
            if todo_policy in ("manual", "off"):
                triage_hint = (
                    f"once today — list numbered in the user's language (policy={todo_policy}; apply replies via "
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
        cs_bits = []
        try:
            cs_ui = _mod("cal_sync").get_sync_ui_summary(BRAIN)
            if cs_ui.get("enabled"):
                if cs_ui.get("open_conflicts"):
                    cs_bits.append(f"{cs_ui['open_conflicts']} open conflict(s) (`atlas.py cal conflicts`)")
                if cs_ui.get("auth_warnings"):
                    cs_bits.append(f"auth renew needed: {', '.join(cs_ui['auth_warnings'])} (`atlas.py cal auth`)")
        except Exception as exc:
            _log_hook_error("session.cal_sync_status", exc)
        try:
            oauth_warns = _mod("gcal_provider").check_oauth_expiry_warnings(BRAIN, warn_after_days=5, max_days=7)
            for ow in oauth_warns or ():
                if ow and ow not in cs_bits:
                    cs_bits.append(ow)
        except Exception as exc:
            _log_hook_error("session.gcal_oauth_warn", exc)
        if cs_bits:
            parts.append("Calendar sync notice: " + " | ".join(cs_bits))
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
        ics_waiting = [f for f in waiting if f.lower().endswith((".ics", ".ics.md"))]
        cloud = s.get("inbox_cloud", "").strip()
        cloud_waiting = [f for f in os.listdir(os.path.expanduser(cloud)) if not f.startswith(".")] \
            if cloud and os.path.isdir(os.path.expanduser(cloud)) else []
        if waiting or cloud_waiting:
            ics_note = f" ({len(ics_waiting)} calendar invite(s) -> `atlas.py mail triage`)" if ics_waiting else ""
            parts.append(f"Inbox: {len(waiting)} item(s) in brain/inbox{ics_note}"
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


def prompt_text(prompt, cwd, session, user_step_meta=None):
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
    explicit_atlas_cmd = bool(re.search(r"(?i)(?:^|\s)/atlas-[a-z-]+", prompt))
    routes = route(prompt, cwd, idx)
    seen = set(sess.get("routed", []))
    root = _root()
    for p, why in routes:
        # Always restore active project mode on explicit re-entry (unless this turn is an explicit `/atlas-*` command).
        if not explicit_atlas_cmd:
            new_project = p["slug"]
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
        if not explicit_atlas_cmd:
            new_routed.append(p["slug"])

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
    if in_project:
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
                if MAIL_RX.search(prompt) or TODO_RX.search(prompt) or CLOSE_RX.search(prompt):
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
        if not c_mode and CLOSE_RX.search(prompt):
            close_proc = _show("_atlas/procedures/close.md", cwd)
            user_close_sk = os.path.join(BRAIN, "skills", "atlas-close", "SKILL.md")
            overlay_bit = f" + {_show('skills/atlas-close/SKILL.md', cwd)}" if os.path.isfile(user_close_sk) else ""
            lines.append(
                f"Atlas close -> Run ready-to-delete close gate and follow {close_proc}{overlay_bit}."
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
            if new_project and not explicit_atlas_cmd:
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
            if user_step_meta is not None:
                cs["last_user_step"] = user_step_meta[0]
                cs["last_user_text"] = user_step_meta[1]
        update_state(_mut_prompt)
    return "\n".join(lines)


# ---------------------------------------------------------------- stop

def autocommit_and_push():
    if not os.path.isdir(os.path.join(BRAIN, ".git")):
        return
    with _git_sync_lock(blocking=True, timeout=3.0) as acquired:
        if not acquired:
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
    """Normalize local `file://` in-brain links and turn recognized bare `brain/` paths into relative Markdown links."""
    import urllib.parse as _up
    brain_real = os.path.normcase(os.path.realpath(BRAIN))
    brain_norm = os.path.normcase(os.path.normpath(BRAIN))

    def _rewrite_file_uri(m):
        lbl, uri = m.group(1), m.group(2)
        raw_p = _up.unquote(uri[7:])
        if raw_p.lower().startswith("localhost/"):
            raw_p = raw_p[9:]
        if len(raw_p) >= 3 and raw_p[0] == "/" and raw_p[2] == ":":
            raw_p = raw_p[1:]
        raw_p_no_anc = raw_p.split("#", 1)[0]
        try:
            c_norm = os.path.normcase(os.path.normpath(raw_p_no_anc))
            c_real = os.path.normcase(os.path.realpath(raw_p_no_anc))
        except OSError:
            return m.group(0)
        if (_ptu_is_under(c_norm, brain_norm) or _ptu_is_under(c_real, brain_real)) and os.path.isfile(raw_p_no_anc):
            href = os.path.relpath(raw_p_no_anc, journal_dir).replace("\\", "/")
            href = _up.quote(href, safe="/:@-._~")
            return f"[{lbl}]({href})"
        return m.group(0)

    out = re.sub(r"\[([^\]]+)\]\((file://[^)\s]+)\)", _rewrite_file_uri, line_text)
    masked = re.sub(r"!?\[[^\]]*\]\([^)]*\)", lambda m: " " * len(m.group(0)), out)
    for m in reversed(list(_mod("graph_engine").BRAIN_PATH_RX.finditer(masked))):
        raw_p = m.group(2)
        rel = raw_p[6:] if raw_p.startswith("brain/") else raw_p
        full = os.path.join(BRAIN, rel)
        if os.path.isfile(full):
            href = _up.quote(os.path.relpath(full, journal_dir).replace("\\", "/"), safe="/:@-._~")
            out = out[:m.start()] + f"[{raw_p}]({href})" + out[m.end():]
    return out


def _truncate_md_safe(text, limit=300):
    """Truncate a daily-log line without cutting mid-`[label](href)` Markdown link or mid-inline-code-span (`` `...` ``)."""
    if len(text) <= limit:
        return text
    code_spans = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            ticks = j - i
            k = j
            closed = -1
            while k < n:
                if text[k] == "`":
                    m_end = k
                    while m_end < n and text[m_end] == "`":
                        m_end += 1
                    if m_end - k == ticks:
                        closed = m_end
                        break
                    k = m_end
                else:
                    k += 1
            if closed > 0:
                code_spans.append((i, closed))
                i = closed
                continue
            i = j
        else:
            i += 1
    spans = list(code_spans)
    for m in re.finditer(r"!?\[[^\]]*\]\([^)]*\)", text):
        ms = m.start()
        if not any(cs <= ms < ce for cs, ce in code_spans):
            spans.append((ms, m.end()))
    cut = limit
    changed = True
    while changed and cut > 0:
        changed = False
        for start, end in spans:
            if start < cut < end:
                cut = start
                changed = True
    if cut <= 0:
        cut = limit
    return text[:cut].rstrip(" ,;:-")


def _clean_atlas_marker_body(raw):
    """Clean a matched `Atlas:` line without truncating valid quoted prose like `Added \"foo\", updated bar.md`."""
    s = (raw or "").strip()
    for m_j in re.finditer(r'(?<!\\)"\s*[,}\]]', s):
        prefix = s[:m_j.start()]
        unesc_quotes = len(re.findall(r'(?<!\\)"', prefix))
        if unesc_quotes % 2 == 0:
            tail = s[m_j.start():]
            if re.match(r'^"\s*(?:,\s*"[A-Za-z0-9_]+"|\s*[}\]])', tail):
                s = prefix
                break
    return s.strip().strip("\\")


_NOTHING_NEW_RX = re.compile(r"^(?:nothing\s+new|nichts\s+neues)(?:\s*\([^)]*\))?\.?$", re.I)


def daily_log(text, context):
    """Append the `Atlas:` line(s) to journal/<year>/<date>.md (0 tokens: the script writes it)."""
    found = [_clean_atlas_marker_body(m.group(1)) for m in MARKER_LINE.finditer(text or "")]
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
        # Rewrite local file:// links & autolink brain paths BEFORE truncating so long URIs never get chopped mid-link.
        linked = _truncate_md_safe(_autolink_daily_entry(f, jdir), 300)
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
                   "now (correction: fix the page and record the lesson in howto/ or brain/skills/; 'from now on': a rule "
                   "in howto/ or brain/settings.md), then end with one line `Atlas: <what changed where>`. Do not repeat the answer.")
REMINDER_CORRECTION_LESSON = (
    "Atlas reminder - a user correction/pushback signal was detected this turn, but only a non-rule/non-skill update "
    "(or `nothing new`) was logged without touching `howto/`, `brain/skills/`, or `settings.md`. Record the reusable "
    "lesson/gotcha in `howto/` or `brain/skills/<name>/SKILL.md` (or propose it concisely for user confirmation, or "
    "briefly confirm if no lasting rule is needed), then end with `Atlas: <what changed where>` or `Atlas: nothing new`. "
    "Do not repeat the rest of the answer."
)
LEARN_SUGGEST = (" This chat has run {n} turns without filing anything: suggest /atlas-learn to the user once.")
_LESSON_MARKER_RX = re.compile(r"(?i)(?<![\w/.-])(?:brain/)?(?:howto/|skills/|settings\.md\b|router\.md\b)")
_LESSON_PROPOSE_RX = re.compile(
    r"(?i)(\?|\b(?:soll\s+ich|m[oö]chtest\s+du|willst\s+du|vorschlag|vorschlagen|"
    r"propose|proposed|shall\s+i|should\s+i|want\s+me\s+to|confirm|best[aä]tig\w*)\b)"
)


def _is_lesson_brain_path(rel_path):
    p = (rel_path or "").replace("\\", "/").lstrip("/").lower()
    if p.startswith("brain/"):
        p = p[6:]
    return (
        p.startswith("howto/")
        or p.startswith("skills/")
        or p in ("settings.md", "router.md")
    )


def _has_correction_lesson(dirty_paths, last_text):
    """Return True when the turn wrote, logged, or explicitly proposed a rule/skill/settings lesson."""
    for rel in (dirty_paths or ()):
        if _is_lesson_brain_path(rel):
            return True
    txt = last_text or ""
    if not txt:
        return False
    for m in MARKER_LINE.finditer(txt):
        line_val = _clean_atlas_marker_body(m.group(1))
        if _LESSON_MARKER_RX.search(line_val):
            return True
    for raw_ln in txt.splitlines():
        if MARKER.match(raw_ln):
            continue
        if _LESSON_MARKER_RX.search(raw_ln) and _LESSON_PROPOSE_RX.search(raw_ln):
            return True
    return False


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


def _decide(session, marker_seen, did_work, dry_run=False, lesson_recorded=False):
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
        mode = s.get("reminder", "signals")
        if marker_seen:
            sess["last_marker"], sess["since_marker"] = _now_iso(), 0
            if signal == "correction" and mode in ("signals", "every-turn", "rare") and not lesson_recorded:
                sess["last_nag"] = _now_iso()
                result[0] = REMINDER_CORRECTION_LESSON
                return
            result[0] = None
            return
        sess["since_marker"] = sess.get("since_marker", 0) + 1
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


def _collect_dirty_brain_paths(update_ts=True):
    """Collect non-deleted dirty paths relative to `brain/` (excluding `_atlas/`, `_secrets/`, `_archive/`)."""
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
                p_part = p_part.strip('"').replace("\\", "/")
                if p_part and not p_part.startswith(("_atlas/", "_secrets/", "_archive/")):
                    dirty.append(p_part)
    else:
        st = _state()
        cutoff = float(st.get("last_autoheal_ts") or (time.time() - 300.0))
        for dp, dns, fns in os.walk(BRAIN):
            dns[:] = [d for d in dns if not d.startswith((".", "_atlas", "_secrets", "_archive"))]
            for fn in fns:
                full = os.path.join(dp, fn)
                try:
                    if os.path.getmtime(full) >= cutoff:
                        dirty.append(os.path.relpath(full, BRAIN).replace("\\", "/"))
                except OSError:
                    continue
        if update_ts:
            now_ts = time.time()
            update_state(lambda cur: cur.__setitem__("last_autoheal_ts", now_ts))
    return dirty


def _auto_heal_dirty_brain_pages(dirty_paths=None):
    """Run zero-token auto-integrity (`[[wikilinks]]`, tag synonyms, `related:` edges, SQLite sync) on dirty `.md` pages."""
    paths = _collect_dirty_brain_paths(update_ts=True) if dirty_paths is None else dirty_paths
    dirty = [p for p in paths if p.lower().endswith(".md")]
    return _mod("graph_engine").auto_heal_dirty_pages(BRAIN, dirty, tag_vocab_map=tag_vocab(), db_path=CACHE)


def _split_shell_segments(cmd):
    return _mod("cli_core").hook_split_shell_segments(cmd)


def __getattr__(name):
    if name == "READONLY_AG_TOOLS":
        return _mod("cli_core").HOOK_READONLY_AG_TOOLS
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _is_readonly_shell_cmd(cmd_raw):
    return _mod("cli_core").hook_is_readonly_shell_cmd(cmd_raw)


def _parse_antigravity_turn(transcript_path):
    return _mod("cli_core").hook_parse_antigravity_turn(transcript_path, AG_WORK, IGNORED_TOOLS)


def _detect_deleted_open_calendar_tasks():
    return _mod("cli_core").hook_detect_deleted_open_calendar_tasks(
        BRAIN, _git, frontmatter, _cal_tokens, _mod("cal_engine"), _mod("cal_sync"),
    )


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
        _ = _decide(session, bool(MARKER.search(last)), did_work, dry_run=True,
                    lesson_recorded=_has_correction_lesson((), last))
        return
    st = _state()
    s = settings()
    ag_did_work = False
    tinfo = None
    if agent == "claude":
        session = str(data.get("session_id") or "")
        last = data.get("last_assistant_message") or ""
        is_worker = _is_native_subagent_payload(data)
    else:
        session = str(data.get("conversationId") or "")
        tp = data.get("transcriptPath")
        tinfo = _inspect_ag_transcript_state(tp, BRAIN) if tp else None
        last, ag_did_work = _parse_antigravity_turn(tp)
        is_worker = (
            _is_native_subagent_payload(data)
            or bool(tinfo and tinfo.get("exists") and (tinfo.get("started_as_worker") or not tinfo.get("has_user_input")))
            or (
                not (tinfo and tinfo.get("exists"))
                and not str(data.get("lastUserInput") or "").strip()
                and session not in st.get("sessions", {})
            )
        )
    context = st.get("sessions", {}).get(session, {}).get("project") or "—"
    marker = bool(MARKER.search(last))

    if is_worker:
        # Swarm workers & background subagents must NEVER trigger `Atlas reminder` extra LLM turns
        # or interfere with `brain/.git` when they didn't touch `brain/` or emit an `Atlas:` line.
        touched_brain = bool(tinfo and tinfo.get("touched_brain"))
        if not marker and not touched_brain:
            return
        if marker and s.get("daily_log", "on") != "off" and not st.get("sessions", {}).get(session, {}).get("do_not_store"):
            try:
                daily_log(last, context)
            except Exception as exc:
                _log_hook_error("stop.daily_log", exc)
        brain_dirty = bool(_git("status", "--porcelain").stdout.strip()) if os.path.isdir(os.path.join(BRAIN, ".git")) else touched_brain
        if not brain_dirty:
            return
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
            return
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
        if agent == "claude":
            if not data.get("stop_hook_active"):
                emit_continue(agent, guard_reason)
            return
        if data.get("continuationActive") or data.get("fullyIdle") is False:
            return
        if data.get("terminationReason") not in (None, "model_stop", "NO_TOOL_CALL"):
            return
        step_tok = str(tinfo.get("last_user_step")) if (tinfo and tinfo.get("last_user_step") is not None) else ""
        key = hashlib.sha256((session + "|" + step_tok + "|" + (data.get("lastUserInput") or "")).encode("utf-8")).hexdigest()[:16]
        g_key = f"guard:{key}"
        st_chk = _state()
        last_g = (st_chk.get("sessions", {}).get(session, {}).get("last_guard") if session else st_chk.get("antigravity_last_guard"))
        if last_g != g_key:
            def _mut_wg(cur):
                if session:
                    _session(cur, session)["last_guard"] = g_key
                else:
                    cur["antigravity_last_guard"] = g_key
            update_state(_mut_wg)
            emit_continue(agent, guard_reason)
        return

    if s.get("daily_log", "on") != "off" and not st.get("sessions", {}).get(session, {}).get("do_not_store"):
        try:
            daily_log(last, context)
        except Exception as exc:
            _log_hook_error("stop.daily_log", exc)
    dirty_paths = []
    try:
        dirty_paths = _collect_dirty_brain_paths(update_ts=True)
    except Exception as exc:
        _log_hook_error("stop.dirty_paths", exc)
    try:
        _auto_heal_dirty_brain_pages(dirty_paths)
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
    lesson_recorded = _has_correction_lesson(dirty_paths, last)
    if agent == "claude":
        if data.get("stop_hook_active"):
            return
        if guard_reason:
            emit_continue(agent, guard_reason)
            return
        tp = data.get("transcript_path")
        did_work = bool(tp and os.path.isfile(tp) and _claude_turn_did_work(tp))
        reason = _decide(session, marker, did_work, lesson_recorded=lesson_recorded)
        if reason:
            emit_continue(agent, reason)
        return
    if data.get("continuationActive") or data.get("fullyIdle") is False:
        return
    if data.get("terminationReason") not in (None, "model_stop", "NO_TOOL_CALL"):
        return
    # Extra per-session state guard (including step index) in case older Antigravity builds omit `continuationActive`.
    step_tok = str(tinfo.get("last_user_step")) if (tinfo and tinfo.get("last_user_step") is not None) else ""
    key = hashlib.sha256((session + "|" + step_tok + "|" + (data.get("lastUserInput") or "")).encode("utf-8")).hexdigest()[:16]
    st_chk = _state()
    sess_chk = st_chk.get("sessions", {}).get(session, {}) if session else {}
    if guard_reason:
        g_key = f"guard:{key}"
        last_g = sess_chk.get("last_guard") if session else st_chk.get("antigravity_last_guard")
        if last_g != g_key:
            def _mut_g(cur):
                if session:
                    _session(cur, session)["last_guard"] = g_key
                else:
                    cur["antigravity_last_guard"] = g_key
            update_state(_mut_g)
            emit_continue(agent, guard_reason)
        return
    last_n = sess_chk.get("last_nudge") if session else st_chk.get("antigravity_last_nudge")
    if last_n == key:
        return
    reason = _decide(session, marker, ag_did_work, lesson_recorded=lesson_recorded)
    if reason:
        def _mut_n(cur):
            if session:
                _session(cur, session)["last_nudge"] = key
            else:
                cur["antigravity_last_nudge"] = key
        update_state(_mut_n)
        emit_continue(agent, reason)


# ---------------------------------------------------------------- main

def main():
    agent = sys.argv[1] if len(sys.argv) > 1 else ""
    event = sys.argv[2] if len(sys.argv) > 2 else ""
    if agent not in ("claude", "antigravity") or event not in ("session", "prompt", "pre_tool_use", "stop"):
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
    if event == "pre_tool_use":
        _emit_pre_tool_use(agent, check_pre_tool_use(agent, data, BRAIN))
        return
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
        if not PROBE and _is_native_subagent_payload(data):
            return
        if agent == "antigravity":
            tinfo = None
            if not PROBE:
                tp = data.get("transcriptPath") or ""
                tinfo = _PRE_TRANSCRIPT_INFO if _PRE_TRANSCRIPT_INFO is not None else (_inspect_ag_transcript_state(tp, BRAIN) if tp else None)
                if _should_skip_ag_prompt(data, tinfo):
                    return
            today = dt.date.today().isoformat()
            st_pre = _state()
            sess_pre = st_pre.get("sessions", {}).get(session, {}) if session else {}
            user_step_meta = None
            if not PROBE and tinfo and tinfo.get("exists") and tinfo.get("last_user_step") is not None:
                cur_step = tinfo["last_user_step"]
                cur_text = tinfo["last_user_text"]
                if sess_pre.get("last_user_step") == cur_step and sess_pre.get("last_user_text") == cur_text:
                    return
                user_step_meta = (cur_step, cur_text)
            started_as_worker = bool(tinfo and tinfo.get("started_as_worker"))
            need_session = PROBE or ((not started_as_worker) and ((not session) or (sess_pre.get("session_injected") != today)))
            s_out = ""
            if need_session:
                # `SessionStart` (`session_warmup`) owns git pull in Antigravity so `PreInvocation` stays <300 ms
                # and never collides with a concurrent `SessionStart` on `.git/index.lock`.
                s_out = session_text(cwd, session, skip_pull=True)
            p_out = prompt_text(prompt, cwd, session, user_step_meta=user_step_meta)
            um_brief = None
            if need_session and s_out and str(settings().get("briefing_user_markdown", "false")).strip().lower() == "true":
                um_brief = _build_user_markdown_briefing(s_out)
            emit_context(agent, event, "\n".join(x for x in (s_out, p_out) if x),
                         persistent=need_session, user_markdown=um_brief)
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
