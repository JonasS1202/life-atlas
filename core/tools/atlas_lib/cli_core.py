"""Atlas core CLI commands, shared file/git/state primitives, wire/probe/check/trace/pulse/inventory/move/adopt/ext (Python 3 stdlib only)."""
import argparse
import ctypes
import datetime as dt
import hashlib
import importlib.util
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time

DEFAULT_UPSTREAM = "https://github.com/JonasS1202/life-atlas.git"
TOOLS_DIR = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)
from atlas_lib import frontmatter, graph_engine

INSTALLED_BRAIN = os.path.normpath(os.path.join(TOOLS_DIR, "..", ".."))
HOOK_FILE = os.path.normpath(os.path.join(TOOLS_DIR, "..", "hooks", "atlas_hook.py"))
CORE_MARK = ("<!-- atlas:start -->", "<!-- atlas:end -->")
ROUTER_MARK = ("<!-- atlas:router:start -->", "<!-- atlas:router:end -->")
HOOK_REL = "_atlas/hooks/atlas_hook.py"
RULE_PREFIX = "atlas-"
LIMITS = {"router_warn": 6000, "router_max": 10000, "index_warn": 8000, "memory_lines": 60, "skills_desc": 2400}
CLOUD = re.compile(r"(?i)(^|[\\/])(onedrive[^\\/]*|dropbox|icloud ?drive|iclouddrive|google ?drive|my drive|"
                   r"mobile documents|nextcloud|pcloud ?drive|box sync)([\\/]|$)")
SECRET_RX = re.compile(
    r"(?i)(?:api[_-]?key|secret|token|passwor[dt]|passwd|pin)\s*[:=]\s*[\"']?[^\s\"'`<>]{8,}|"
    r"\bsk-[A-Za-z0-9_-]{20,}|\bsk_live_[A-Za-z0-9]{16,}|"
    r"\bghp_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{20,}|"
    r"\bya29\.[A-Za-z0-9_-]{20,}|\bGOCSPX-[A-Za-z0-9_-]{15,}|"
    r"\bxox[baprs]-[A-Za-z0-9-]{10,}|"
    r"\bAKIA[0-9A-Z]{16}\b|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
_HARD_SECRET_RX = re.compile(
    r"\bsk-[A-Za-z0-9_-]{20,}|\bsk_live_[A-Za-z0-9]{16,}|"
    r"\bghp_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{20,}|"
    r"\bya29\.[A-Za-z0-9_-]{20,}|\bGOCSPX-[A-Za-z0-9_-]{15,}|"
    r"\bxox[baprs]-[A-Za-z0-9-]{10,}|"
    r"\bAKIA[0-9A-Z]{16}\b|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
_KV_SECRET_RX = re.compile(
    r"(?i)(?:api[_-]?key|secret|token|passwor[dt]|passwd|pin)\s*[:=]\s*([\"']?)([^\s\"'`<>]{8,})"
)
_CODE_EXTS_SECRET_FILTER = frozenset((".py", ".js", ".ts", ".tsx", ".jsx", ".ps1", ".sh", ".cs", ".go", ".rs", ".java", ".rb", ".php"))
_CODE_EXPR_VAL_RX = re.compile(
    r"^(?:[A-Za-z_][\w.]*\(|[A-Za-z_][\w.]*\[|"
    r"(?:os\.environ|env|args|cfg|config|self|params|headers|data|res|resp)\.[A-Za-z_][\w.]*|"
    r"\$\{?[A-Za-z_][\w]*\}?|(?:None|True|False|null|undefined)$)"
)


def _line_has_possible_secret(line, rel=""):
    if not SECRET_RX.search(line):
        return False
    ext = os.path.splitext(rel)[1].lower()
    if ext not in _CODE_EXTS_SECRET_FILTER:
        return True
    if _HARD_SECRET_RX.search(line):
        return True
    for m in _KV_SECRET_RX.finditer(line):
        quote_ch, val = m.group(1), m.group(2)
        if quote_ch:
            return True
        if not _CODE_EXPR_VAL_RX.match(val):
            return True
    return False


# ================================================================= helpers

def now_iso():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _age_days(iso):
    """Safe UTC age in days for an ISO-8601 timestamp (handles trailing `Z`, naive dates, malformed strings)."""
    if not iso:
        return None
    try:
        then = dt.datetime.fromisoformat(str(iso).strip().replace("Z", "+00:00"))
        if then.tzinfo is None:
            then = then.replace(tzinfo=dt.timezone.utc)
        return (dt.datetime.now(dt.timezone.utc) - then).total_seconds() / 86400.0
    except (ValueError, TypeError):
        return None


def _yaml_quote_scalar(val):
    return frontmatter.yaml_quote_scalar(val)


def stamp():
    return dt.datetime.now().strftime("%Y-%m-%d_%H%M%S")


def fwd(p):
    return os.path.normpath(p).replace("\\", "/")


def say(msg=""):
    sys.stdout.write(msg + "\n")


def read(path, limit=None):
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read(limit) if limit else fh.read()


def write(path, text):
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8-sig") as fh:
        text = fh.read()
    return json.loads(text) if text.strip() else default


def dump_json(path, data):
    write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def sha256_file(path, bufsize=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(bufsize)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def manifest(path):
    """{relative path: sha256 or symlink target} for a file, symlink, or directory tree (does not follow symlinks)."""
    if os.path.islink(path):
        return {".": "symlink:" + os.readlink(path)}
    if os.path.isfile(path):
        return {".": sha256_file(path)}
    out = {}
    for dp, dns, fns in os.walk(path, followlinks=False):
        keep_dns = []
        for d in dns:
            dfull = os.path.join(dp, d)
            if os.path.islink(dfull):
                out[fwd(os.path.relpath(dfull, path))] = "symlink:" + os.readlink(dfull)
            else:
                keep_dns.append(d)
        dns[:] = keep_dns
        for fn in fns:
            full = os.path.join(dp, fn)
            rel = fwd(os.path.relpath(full, path))
            out[rel] = ("symlink:" + os.readlink(full)) if os.path.islink(full) else sha256_file(full)
    return out


def paths(args):
    """(root, brain) from --root, $ATLAS_ROOT or the location of this tool."""
    root = getattr(args, "root", None) or os.environ.get("ATLAS_ROOT")
    if root:
        root = os.path.normpath(os.path.abspath(os.path.expanduser(root)))
        return root, os.path.join(root, "brain")
    brain = INSTALLED_BRAIN
    st = load_json(os.path.join(brain, "_atlas", "state.json"), {}) if os.path.isdir(brain) else {}
    return os.path.normpath(st.get("root") or os.path.dirname(brain)), brain


def state_path(brain):
    return os.path.join(brain, "_atlas", "state.json")


def get_state(brain):
    try:
        return load_json(state_path(brain), {})
    except ValueError:
        return {}


def set_state(brain, **kv):
    st = get_state(brain)
    st.update(kv)
    dump_json(state_path(brain), st)


def run_id(brain, suffix):
    """Unique folder name under _atlas/migrations (two runs in the same second must not share a journal)."""
    base = os.path.join(brain, "_atlas", "migrations")
    suffix = re.sub(r"[^\w-]+", "-", suffix).strip("-")[:40] or "run"
    rid, n = f"{stamp()}_{suffix}", 1
    while os.path.exists(os.path.join(base, rid)):
        n += 1
        rid = f"{stamp()}_{suffix}-{n}"
    return rid


def render(text, values):
    for k, v in values.items():
        text = text.replace("{{" + k + "}}", v)
    return text


def replace_block(text, start, end, block):
    """Replace the managed block between markers, or append it. Returns the new text."""
    if start in text and end in text and text.index(start) < text.index(end):
        return text[: text.index(start)] + block + text[text.index(end) + len(end):]
    sep = "" if not text or text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
    return text + sep + block + "\n"


def remove_block(text, start, end):
    if start in text and end in text:
        new = text[: text.index(start)] + text[text.index(end) + len(end):]
        return re.sub(r"\n{3,}", "\n\n", new).strip() + "\n" if new.strip() else ""
    return text


def short_path(path):
    """Windows: 8.3 path without spaces, so hook commands work in cmd, PowerShell and bash alike."""
    if os.name != "nt" or " " not in path:
        return path
    try:
        buf = ctypes.create_unicode_buffer(1024)
        if ctypes.windll.kernel32.GetShortPathNameW(path, buf, 1024):
            return buf.value
    except Exception:
        pass
    return path


def cmd_quote(path, shell="posix"):
    if shell == "cmd":
        p = os.path.normpath(short_path(path)).replace("/", "\\")
        return f'"{p}"' if any(c in p for c in ' &()[]{}^=;!+\',`~') else p
    p = fwd(short_path(path))
    if os.name == "nt":
        return f'"{p}"' if any(c in p for c in ' "$&()[]{}^=;!+\',`~') else p
    return shlex.quote(p)


def backup(brain, path, tag):
    if not os.path.exists(path):
        return None
    dst_dir = os.path.join(brain, "_atlas", "migrations", tag, "wiring-backup")
    os.makedirs(dst_dir, exist_ok=True)
    src = os.path.abspath(path)
    name = hashlib.sha1(src.encode("utf-8")).hexdigest()[:10] + "_" + os.path.basename(src)
    dst = os.path.join(dst_dir, name)
    with open(os.path.join(dst_dir, "index.txt"), "a", encoding="utf-8", newline="\n") as fh:
        fh.write(f"{name}\t{fwd(src)}\n")
    if os.path.isdir(path):
        shutil.copytree(path, dst, dirs_exist_ok=True)
    else:
        shutil.copy2(path, dst)
    return dst


def _git(repo, *a, timeout=60):
    return subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True, timeout=timeout,
                          encoding="utf-8", errors="replace")


def hook_module(brain):
    """The installed hook as a module, pointed at `brain` (shares the registry and cache logic)."""
    path = os.path.join(brain, HOOK_REL) if os.path.isfile(os.path.join(brain, HOOK_REL)) else HOOK_FILE
    spec = importlib.util.spec_from_file_location("atlas_hook", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.BRAIN = brain
    mod.STATE = state_path(brain)
    mod.CACHE = os.path.join(brain, "_atlas", "cache", "index.sqlite")
    mod.ERR_LOG = os.path.join(brain, "_atlas", "cache", "hook_errors.log")
    mod.CONFLICTS_FILE = os.path.join(brain, "_atlas", "conflicts.json")
    return mod


def registry(brain):
    hk = hook_module(brain)
    return hk.projects(hk.load_index())


def inside(path, root):
    p, r = fwd(os.path.abspath(path)).lower(), fwd(os.path.abspath(root)).lower().rstrip("/")
    return p == r or p.startswith(r + "/")


# ================================================================= init

def cmd_init(args):
    src = os.path.abspath(args.source)
    root, brain = paths(args)
    for need in ("core", "skeleton"):
        if not os.path.isdir(os.path.join(src, need)):
            sys.exit(f"--source {src} is not a life-atlas checkout (missing {need}/)")
    if CLOUD.search(root):
        sys.exit(f"Refusing: {root} is inside a cloud-sync folder (charter §6). Choose a local folder.")
    if os.path.exists(brain) and os.listdir(brain):
        sys.exit(f"Refusing: {brain} exists and is not empty. For an existing Atlas use core-apply.")
    if os.path.isdir(os.path.join(root, ".git")):
        sys.exit(f"Refusing: {root} is itself a Git repository. ROOT must be a plain folder; the brain is the repo.")
    modules = [m for m in (args.modules or "").split(",") if m]
    for m in modules:
        if not os.path.isdir(os.path.join(src, "modules", m)):
            sys.exit(f"Unknown module: {m}")
    values = {"ROOT": fwd(root), "USER_NAME": args.name or "the user", "LANGUAGE": args.language or "English",
              "DATE": dt.date.today().isoformat()}
    plan = _copy_plan(os.path.join(src, "skeleton"), brain) + _copy_plan(os.path.join(src, "core"),
                                                                         os.path.join(brain, "_atlas"))
    for m in modules:
        mdir = os.path.join(src, "modules", m)
        if os.path.isdir(os.path.join(mdir, "core")):
            plan += _copy_plan(os.path.join(mdir, "core"), os.path.join(brain, "_atlas"))
        if os.path.isdir(os.path.join(mdir, "home")):
            plan += _copy_plan(os.path.join(mdir, "home"), brain)
    say(f"init: ROOT {root}, brain with {len(plan)} files, modules: {', '.join(modules) or 'none'}")
    if not args.execute:
        say("Dry run. Add --execute to create it.")
        return
    core_dir = os.path.join(brain, "_atlas") + os.sep
    for s, d in plan:
        os.makedirs(os.path.dirname(d), exist_ok=True)
        # Skeleton and module home files get placeholders filled; the core is copied verbatim so that core-diff can
        # compare it byte for byte with a newer life-atlas checkout.
        if not d.startswith(core_dir) and d.endswith((".md", ".gitignore", ".ignore")):
            write(d, render(read(s), values))
        else:
            shutil.copy2(s, d)
    write(os.path.join(brain, "ROUTER.md"), render(read(os.path.join(src, "core", "templates", "router.md")), values))
    for d in ("inbox", "journal", "people", "areas", "projects", "howto", "self", "calendar", "coach",
              os.path.join("coach", "workouts"), "skills", "_secrets",
              "_archive", os.path.join("_atlas", "memory"), os.path.join("_atlas", "migrations")):
        os.makedirs(os.path.join(brain, d), exist_ok=True)
    from atlas_lib import cli_update as _cu; _cu._ensure_coach_index_link(brain, execute=True)
    os.makedirs(os.path.join(root, "code"), exist_ok=True)
    mem = os.path.join(brain, "_atlas", "memory", "MEMORY.md")
    if not os.path.exists(mem):
        write(mem, "# Atlas memory (notepad)\n\nShort notes only. Lessons move to `howto/` at the next /atlas-check; "
                   f"keep this file under {LIMITS['memory_lines']} lines (it loads into every Claude chat).\n")
    set_state(brain, installed=now_iso(), version=read(os.path.join(brain, "_atlas", "VERSION")).strip(),
              language=values["LANGUAGE"], modules=modules, source=fwd(src), root=fwd(root),
              user_name=args.name or "the user")
    _cu._write_base(brain, src, modules, root)
    if not os.path.isdir(os.path.join(brain, ".git")):
        _git(brain, "init", "-q")
        _git(brain, "symbolic-ref", "HEAD", "refs/heads/main")
    if not _git(brain, "config", "user.email").stdout.strip():
        _git(brain, "config", "user.name", "Atlas")
        _git(brain, "config", "user.email", "atlas@localhost")
    _git(brain, "add", "-A")
    _git(brain, "commit", "-q", "-m", "atlas: initial structure")
    say(f"Created {brain} (Git) and {os.path.join(root, 'code')}. Next: wire.")


def _copy_plan(base, target):
    out = []
    for dp, dns, fns in os.walk(base):
        dns[:] = [d for d in dns if d != "__pycache__"]
        for fn in fns:
            if fn.endswith((".pyc", ".pyo")):
                continue
            s = os.path.join(dp, fn)
            out.append((s, os.path.join(target, os.path.relpath(s, base))))
    return out


# ================================================================= wire / unwire / routes

def _hook_cmd(brain, python, agent, event, platform_name=None):
    is_win = (os.name == "nt") if platform_name is None else (platform_name == "nt")
    hook_path = os.path.join(brain, HOOK_REL)
    if is_win and agent == "antigravity":
        # Antigravity executes hooks on Windows via `cmd /c`, where forward slashes in the binary path break execution.
        py_p = os.path.normpath(short_path(python)).replace("/", "\\")
        hk_p = os.path.normpath(short_path(hook_path)).replace("/", "\\")
        py_q = f'"{py_p}"' if any(c in py_p for c in ' &()[]{}^=;!+\',`~') else py_p
        hk_q = f'"{hk_p}"' if any(c in hk_p for c in ' &()[]{}^=;!+\',`~') else hk_p
        return f"{py_q} -I {hk_q} {agent} {event}"
    if is_win:
        py_p = fwd(short_path(python))
        hk_p = fwd(short_path(hook_path))
        py_q = f'"{py_p}"' if any(c in py_p for c in ' "$&()[]{}^=;!+\',`~') else py_p
        hk_q = f'"{hk_p}"' if any(c in hk_p for c in ' "$&()[]{}^=;!+\',`~') else hk_p
        return f"{py_q} -I {hk_q} {agent} {event}"
    return f"{shlex.quote(fwd(python))} -I {shlex.quote(fwd(hook_path))} {agent} {event}"


def _skills(brain):
    """[(name, folder)]: core skills (_atlas/skills) and the user's grown skills (brain/skills, e.g. from /atlas-learn)."""
    out = {}
    for sdir in (os.path.join(brain, "_atlas", "skills"), os.path.join(brain, "skills")):
        if os.path.isdir(sdir):
            for d in sorted(os.listdir(sdir)):
                if os.path.isfile(os.path.join(sdir, d, "SKILL.md")):
                    out.setdefault(d, os.path.join(sdir, d))
    return sorted(out.items())


def _home_rel(user_home, path):
    rel = os.path.relpath(path, user_home)
    return "~/" + fwd(rel) if not rel.startswith("..") and not os.path.isabs(rel) else fwd(path)


def _targets(agent, scope, root, user_home):
    """Where the wiring goes. Project scope: ROOT (the folder you open). User scope: the user's agent config."""
    if agent == "claude":
        base = os.path.join(root if scope == "project" else user_home, ".claude")
        return {"router": os.path.join(root, "CLAUDE.md") if scope == "project" else os.path.join(base, "CLAUDE.md"),
                "hooks": os.path.join(base, "settings.json"), "skills": os.path.join(base, "skills"),
                "rules": os.path.join(base, "rules") if scope == "project" else None,
                "agents": os.path.join(base, "agents")}
    slug = re.sub(r"[^a-z0-9-]+", "-", os.path.basename(os.path.abspath(root)).lower()).strip("-") or "atlas"
    pname = f"atlas-subagents-{slug}"
    if scope == "project":
        return {"router": os.path.join(root, "GEMINI.md"), "hooks": os.path.join(root, ".agents", "hooks.json"),
                "skills": os.path.join(root, ".agents", "skills"), "rules": os.path.join(root, ".agents", "rules"),
                "ag_plugin": os.path.join(root, ".agents", "plugins", "atlas-subagents"), "ag_plugin_name": pname}
    g = os.path.join(user_home, ".gemini")
    pname_user = f"{pname}-user"
    return {"router": os.path.join(g, "AGENTS.md"), "hooks": os.path.join(g, "config", "hooks.json"),
            "skills": os.path.join(g, "config", "skills"), "rules": None,
            "ag_plugin": os.path.join(g, "config", "plugins", pname_user), "ag_plugin_name": pname_user}


def cmd_wire(args, remove=False):
    root, brain = paths(args)
    user_home = os.path.abspath(os.path.expanduser(args.user_home or "~"))
    python = os.path.abspath(args.python or sys.executable)
    key = f"{args.agent}:{args.scope}"
    if not remove and not os.path.isfile(os.path.join(brain, HOOK_REL)):
        sys.exit(f"No Atlas brain at {brain} (missing {HOOK_REL}).")
    st_pre = get_state(brain)
    prev_wired_entry = (st_pre.get("wired") or {}).get(key) if isinstance(st_pre.get("wired"), dict) else None
    prev_managed_skills = list(prev_wired_entry.get("skills") or []) if isinstance(prev_wired_entry, dict) else []
    t = _targets(args.agent, args.scope, root, user_home)
    changes = (_wire_claude if args.agent == "claude" else _wire_antigravity)(args, root, brain, user_home, python,
                                                                              remove, t)
    changes += _skill_changes(brain, t["skills"], remove, managed_skills=prev_managed_skills)
    if t["rules"]:
        changes += _rule_changes(brain, root, args.agent, t["rules"], remove)
    if t.get("agents"):
        changes += _agent_changes(brain, t["agents"], remove)
    if t.get("ag_plugin"):
        changes += _ag_subagent_changes(brain, t["ag_plugin"], t["ag_plugin_name"], remove)
    say(f"{'unwire' if remove else 'wire'} {key}: {len(changes)} change(s)")
    for path, _new, desc in changes:
        say(f"  {fwd(path)}: {desc}")
    if not args.execute:
        say("Dry run. Add --execute to apply (each changed file is backed up first).")
        return
    tag = run_id(brain, f"{'unwire' if remove else 'wire'}-{args.agent}-{args.scope}")
    _apply(brain, changes, tag)
    st = get_state(brain)
    wired = dict(st.get("wired", {})) if isinstance(st.get("wired"), dict) else {}
    if remove:
        wired.pop(key, None)
        granted = st.get("granted", {})
        granted.pop(key, None)
        set_state(brain, granted=granted)
    else:
        wired[key] = {
            "hooks": fwd(t["hooks"]),
            "python": fwd(python),
            "router_mode": args.router_mode,
            "grant": bool(getattr(args, "grant", False)),
            "skills": [name for name, _folder in _skills(brain)],
        }
        if os.path.isdir(os.path.join(brain, "coach")):
            os.makedirs(os.path.join(brain, "coach", "workouts"), exist_ok=True)
            from atlas_lib import cli_update as _cu
            _cu._ensure_coach_index_link(brain, execute=True)
    extra = {}
    if args.agent == "antigravity":
        prev_rc = st.get("antigravity_router_copy")
        if isinstance(prev_rc, dict):
            rc_map = dict(prev_rc)
        elif isinstance(prev_rc, str) and prev_rc:
            rc_map = {"project": prev_rc}
        else:
            rc_map = {}
        if not remove and args.router_mode == "copy":
            rc_map[args.scope] = fwd(t["router"])
        else:
            rc_map.pop(args.scope, None)
        extra["antigravity_router_copy"] = rc_map
        if not remove:  # global Antigravity rules that existed before Atlas are the user's, not /learn output
            pre = [os.path.normcase(i["path"]) for i in hook_module(brain).foreign_items(root, user_home) if i["global"]]
            extra["gemini_snapshot"] = sorted(set(st.get("gemini_snapshot", [])) | set(pre))
    set_state(brain, wired=wired, **extra)
    say(f"Applied. Backups: _atlas/migrations/{tag}/wiring-backup/")


def _apply(brain, changes, tag):
    for path, _new, _desc in changes:  # all backups first, so a failure leaves nothing half-wired
        backup(brain, path, tag)
    for path, new, _desc in changes:
        if new is None:
            parent = os.path.dirname(path)
            if os.path.isdir(path):
                shutil.rmtree(path)
            elif os.path.exists(path):
                os.remove(path)
            if os.path.basename(parent) == "plugins" and os.path.isdir(parent) and not os.listdir(parent):
                try:
                    os.rmdir(parent)
                except OSError:
                    pass
        elif isinstance(new, bytes):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as fh:
                fh.write(new)
        else:
            write(path, new)


def _router_block(agent, scope, root, brain, user_home, mode):
    router = os.path.join(brain, "ROUTER.md")
    if agent == "claude":
        target = "@" + (fwd(os.path.relpath(router, root)) if scope == "project" else fwd(router))
    elif mode == "copy":
        target = f"{ROUTER_MARK[0]}\n{read(router).strip()}\n{ROUTER_MARK[1]}"
    else:
        target = "@[Atlas router](" + (fwd(os.path.relpath(router, root)) if scope == "project"
                                        else _home_rel(user_home, router)) + ")"
    return (f"{CORE_MARK[0]}\n<!-- Managed by Atlas (atlas.py wire). The router of this Atlas: -->\n{target}\n"
            f"{CORE_MARK[1]}")


def _wire_claude(args, root, brain, user_home, python, remove, t):
    changes = []
    old = read(t["router"]) if os.path.exists(t["router"]) else ""
    block = _router_block("claude", args.scope, root, brain, user_home, args.router_mode)
    new = remove_block(old, *CORE_MARK) if remove else replace_block(old, *CORE_MARK, block)
    if new != old:
        changes.append((t["router"], new if new.strip() else None, "router import"))
    try:
        settings = load_json(t["hooks"], {})
    except ValueError:
        sys.exit(f"{t['hooks']} is not valid JSON. Fix it first; Atlas never overwrites a file it cannot read.")
    before = json.dumps(settings, sort_keys=True)
    hooks = settings.setdefault("hooks", {})
    _claude_hooks = (
        ("session", "SessionStart", 15, None),
        ("prompt", "UserPromptSubmit", 10, None),
        ("pre_tool_use", "PreToolUse", 10, "Write|Edit|MultiEdit|Bash|Read"),
        ("stop", "Stop", 30, None),
    )
    for event, hook_event, timeout, matcher in _claude_hooks:
        entries = [e for e in hooks.get(hook_event, []) if "atlas_hook.py" not in json.dumps(e)]
        if not remove:
            entry = {"hooks": [{"type": "command", "command": _hook_cmd(brain, python, "claude", event),
                                "timeout": timeout}]}
            if matcher:
                entry["matcher"] = matcher
            entries.append(entry)
        if entries:
            hooks[hook_event] = entries
        else:
            hooks.pop(hook_event, None)
    if not hooks:
        settings.pop("hooks", None)
    mem = fwd(os.path.join(brain, "_atlas", "memory"))
    if remove:
        if settings.get("autoMemoryDirectory") == mem:
            settings.pop("autoMemoryDirectory")
    else:
        settings["autoMemoryDirectory"] = mem
    # Permissions: project scope needs nothing for ROOT itself (it is the working folder). External project folders
    # (outside ROOT) become additional directories so Atlas can work in them from the Atlas chat.
    perms = settings.setdefault("permissions", {})
    dirs, allow = perms.get("additionalDirectories", []), perms.get("allow", [])
    wanted_dirs, wanted_rules = [], []
    if args.grant and not remove:
        ext = [p for proj in registry(brain) for p in proj["resolved"] if not inside(p, root)]
        if args.scope == "user":
            ext.append(root)
        for p in ext:
            hp = _home_rel(user_home, os.path.abspath(os.path.expanduser(p)))
            wanted_dirs.append(hp)
            perm = hp if hp.startswith("~/") else "//" + hp.lstrip("/")
            wanted_rules += [f"Edit({perm}/**)", f"Read({perm}/**)"]
    managed = set(get_state(brain).get("granted", {}).get(f"claude:{args.scope}", []))
    dirs = [d for d in dirs if d not in managed] + [d for d in wanted_dirs if d not in dirs]
    allow = [r for r in allow if r not in managed] + [r for r in wanted_rules if r not in allow]
    perms["additionalDirectories"], perms["allow"] = dirs, allow
    for k in ("additionalDirectories", "allow"):
        if not perms[k]:
            perms.pop(k)
    if not perms:
        settings.pop("permissions", None)
    if json.dumps(settings, sort_keys=True) != before:
        changes.append((t["hooks"], (json.dumps(settings, indent=2, ensure_ascii=False) + "\n") if settings else None,
                        "hooks, autoMemoryDirectory" + (", permissions" if (wanted_dirs or managed) else "")))
    if args.execute and not remove:
        granted = get_state(brain).get("granted", {})
        granted[f"claude:{args.scope}"] = sorted(set(wanted_dirs) | set(wanted_rules))
        set_state(brain, granted=granted)
    return changes


def _wire_antigravity(args, root, brain, user_home, python, remove, t):
    changes = []
    old = read(t["router"]) if os.path.exists(t["router"]) else ""
    block = _router_block("antigravity", args.scope, root, brain, user_home, args.router_mode)
    new = remove_block(old, *CORE_MARK) if remove else replace_block(old, *CORE_MARK, block)
    if new != old:
        changes.append((t["router"], new if new.strip() else None, f"router block ({args.router_mode})"))
    try:
        hooks = load_json(t["hooks"], {})
    except ValueError:
        sys.exit(f"{t['hooks']} is not valid JSON. Fix it first; Atlas never overwrites a file it cannot read.")
    before = json.dumps(hooks, sort_keys=True)
    if remove:
        hooks.pop("atlas", None)
    else:
        hooks["atlas"] = {
            "SessionStart": [{"type": "command", "command": _hook_cmd(brain, python, "antigravity", "session"),
                              "timeout": 15}],
            "PreInvocation": [{"type": "command", "command": _hook_cmd(brain, python, "antigravity", "prompt"),
                               "timeout": 15}],
            "PreToolUse": [{
                "matcher": "write_file|edit_file|replace_file_content|multi_replace_file_content|write_to_file|run_command|read_file|view_file",
                "hooks": [{"type": "command", "command": _hook_cmd(brain, python, "antigravity", "pre_tool_use"),
                           "timeout": 10}],
            }],
            "Stop": [{"type": "command", "command": _hook_cmd(brain, python, "antigravity", "stop"), "timeout": 30}],
        }
    if json.dumps(hooks, sort_keys=True) != before:
        changes.append((t["hooks"], (json.dumps(hooks, indent=2, ensure_ascii=False) + "\n") if hooks else None,
                        "hook 'atlas'"))
    return changes


def _skill_changes(brain, target_dir, remove, managed_skills=None):
    out = []
    values = {"BRAIN": fwd(brain)}
    cur_skills = _skills(brain)
    keep_names = {name for name, _folder in cur_skills}
    managed_set = set(managed_skills or []) | keep_names
    for name, folder in cur_skills:
        skill_dst_dir = os.path.join(target_dir, name)
        dst = os.path.join(skill_dst_dir, "SKILL.md")
        if remove:
            if os.path.exists(dst) or os.path.isdir(skill_dst_dir):
                out.append((skill_dst_dir, None, f"remove skill {name}"))
            continue
        text = render(read(os.path.join(folder, "SKILL.md")), values)
        grown_md = os.path.join(brain, "skills", name, "SKILL.md")
        if os.path.isfile(grown_md) and os.path.normcase(os.path.abspath(os.path.join(folder, "SKILL.md"))) != os.path.normcase(os.path.abspath(grown_md)):
            note = f"\nAlso read `{fwd(grown_md)}` for user-specific accounts, rules, and context mappings.\n"
            if fwd(grown_md) not in text:
                text = text.rstrip("\n") + "\n" + note
        if not os.path.exists(dst) or read(dst) != text:
            out.append((dst, text, f"skill {name}"))
        grown_dir = os.path.join(brain, "skills", name)
        asset_roots = [folder]
        if os.path.isdir(grown_dir) and os.path.normcase(os.path.abspath(grown_dir)) != os.path.normcase(os.path.abspath(folder)):
            asset_roots.append(grown_dir)
        seen_rel = set()
        for aroot in reversed(asset_roots):  # user grown files override core extras if both exist
            for dp, dns, fns in os.walk(aroot):
                dns[:] = sorted(d for d in dns if not d.startswith(".") and d != "__pycache__")
                for fn in sorted(fns):
                    if fn == "SKILL.md" or fn.startswith(".") or fn.endswith((".pyc", ".pyo")):
                        continue
                    src = os.path.join(dp, fn)
                    rel_sub = fwd(os.path.relpath(src, aroot))
                    if rel_sub in seen_rel:
                        continue
                    seen_rel.add(rel_sub)
                    d2 = os.path.join(skill_dst_dir, *rel_sub.split("/"))
                    if not os.path.exists(d2) or sha256_file(d2) != sha256_file(src):
                        with open(src, "rb") as fh:
                            raw_bytes = fh.read()
                        out.append((d2, raw_bytes, f"skill file {name}/{rel_sub}"))
        # Clean up deleted/stale asset files inside this Atlas-managed skill directory
        if os.path.isdir(skill_dst_dir):
            expected_files = {"SKILL.md"} | seen_rel
            for dp, dns, fns in os.walk(skill_dst_dir):
                dns[:] = sorted(d for d in dns if not d.startswith(".") and d != "__pycache__")
                for fn in sorted(fns):
                    if fn.startswith(".") or fn.endswith((".pyc", ".pyo")):
                        continue
                    full_d = os.path.join(dp, fn)
                    rel_d = fwd(os.path.relpath(full_d, skill_dst_dir))
                    if rel_d not in expected_files:
                        out.append((full_d, None, f"remove stale skill file {name}/{rel_d}"))
    # Clean up orphaned Atlas-managed skills (removed from core or brain/skills); never touch foreign user skills
    if os.path.isdir(target_dir):
        for entry in sorted(os.listdir(target_dir)):
            full_e = os.path.join(target_dir, entry)
            if not os.path.isdir(full_e):
                continue
            if remove:
                if entry in managed_set and entry not in keep_names:
                    out.append((full_e, None, f"remove skill {entry}"))
            elif entry not in keep_names and (entry in managed_set or entry.startswith(RULE_PREFIX)):
                out.append((full_e, None, f"remove orphaned skill {entry}"))
    return out


def _agent_changes(brain, target_dir, remove):
    """Claude Code subagents shipped with the core (atlas-search, atlas-maintainer)."""
    out, keep = [], set()
    src_dir = os.path.join(brain, "_atlas", "agents")
    if not remove and os.path.isdir(src_dir):
        for fn in sorted(os.listdir(src_dir)):
            if fn.startswith(RULE_PREFIX) and fn.endswith(".md"):
                keep.add(fn)
                text = render(read(os.path.join(src_dir, fn)), {"BRAIN": fwd(brain)})
                dst = os.path.join(target_dir, fn)
                if not os.path.exists(dst) or read(dst) != text:
                    out.append((dst, text, f"subagent {fn}"))
    if os.path.isdir(target_dir):
        for fn in os.listdir(target_dir):
            if fn.startswith(RULE_PREFIX) and fn.endswith(".md") and fn not in keep:
                out.append((os.path.join(target_dir, fn), None, f"remove subagent {fn}"))
    return out


def _ag_subagent_changes(brain, plugin_dir, plugin_name, remove):
    """Antigravity local plugin bundle (`plugin.json` + `agents/*.md`) exposing `atlas-search` & `atlas-maintainer`."""
    if remove:
        if os.path.exists(plugin_dir):
            return [(plugin_dir, None, f"remove Antigravity plugin {os.path.basename(plugin_dir)}")]
        return []
    src_dir = os.path.join(brain, "_atlas", "agents")
    if not os.path.isdir(src_dir):
        return []
    out, keep = [], set()
    manifest_path = os.path.join(plugin_dir, "plugin.json")
    manifest_text = json.dumps(
        {"name": plugin_name, "description": "Atlas search and maintenance subagents."},
        indent=2,
        ensure_ascii=False,
    ) + "\n"
    if not os.path.exists(manifest_path) or read(manifest_path) != manifest_text:
        out.append((manifest_path, manifest_text, "Antigravity subagent plugin manifest"))
    agents_dir = os.path.join(plugin_dir, "agents")
    for fn in sorted(os.listdir(src_dir)):
        if not (fn.startswith(RULE_PREFIX) and fn.endswith(".md")):
            continue
        keep.add(fn)
        rendered = render(read(os.path.join(src_dir, fn)), {"BRAIN": fwd(brain)})
        fm = graph_engine.parse_frontmatter(rendered)
        body = rendered[graph_engine.frontmatter_end_offset(rendered):].lstrip("\n")
        name = graph_engine.as_str(fm.get("name")) or os.path.splitext(fn)[0]
        desc = graph_engine.as_str(fm.get("description")) or f"Atlas subagent {name}"
        raw_tools = str(fm.get("tools") or "")
        if "Edit" in raw_tools or "Write" in raw_tools or "maintainer" in name:
            ag_tools = "[read_file, edit_file, write_file, run_command, manage_task]"
        else:
            ag_tools = "[read_file, run_command, manage_task]"
        ag_md = (
            "---\n"
            f"name: {name}\n"
            f"description: {json.dumps(desc, ensure_ascii=False)}\n"
            "subagent: true\n"
            "mainAgent: false\n"
            f"tools: {ag_tools}\n"
            "---\n\n"
            + body.rstrip("\n") + "\n"
        )
        dst = os.path.join(agents_dir, fn)
        if not os.path.exists(dst) or read(dst) != ag_md:
            out.append((dst, ag_md, f"Antigravity subagent {fn}"))
    if os.path.isdir(agents_dir):
        for fn in os.listdir(agents_dir):
            if fn.startswith(RULE_PREFIX) and fn.endswith(".md") and fn not in keep:
                out.append((os.path.join(agents_dir, fn), None, f"remove Antigravity subagent {fn}"))
    return out


def _rule_text(agent, proj, rel_path, root, brain):
    page = fwd(os.path.relpath(os.path.join(brain, proj["page"]), root))
    body = (f"<!-- Generated by Atlas (atlas.py routes). Edit {page} instead; this file is rewritten. -->\n"
            f"Project **{proj['title']}**: before working in `{rel_path}/` read `{page}` (never-miss rules, how to "
            "build and test) and the repository's own agent files. Then work there like a normal coding agent; "
            "file lasting insights on that page at the end of a work unit.\n")
    if agent == "claude":
        return f'---\npaths:\n  - "{rel_path}/**"\n---\n' + body
    return f"---\ntrigger: glob\nglobs: {rel_path}/**\n---\n" + body


def _rule_changes(brain, root, agent, rules_dir, remove):
    """Per-project path rules for projects inside ROOT: loaded by the agent only when it touches that folder."""
    out, keep = [], set()
    if not remove:
        for proj in registry(brain):
            if str(proj.get("status") or "").strip().lower() in ("done", "archived"):
                continue
            for full in proj["resolved"]:
                if not inside(full, root) or inside(full, brain):
                    continue
                rel = fwd(os.path.relpath(full, root))
                name = f"{RULE_PREFIX}{re.sub(r'[^a-z0-9-]+', '-', proj['slug'].lower()).strip('-')}.md"
                keep.add(name)
                text = _rule_text(agent, proj, rel, root, brain)
                dst = os.path.join(rules_dir, name)
                if not os.path.exists(dst) or read(dst) != text:
                    out.append((dst, text, f"project rule {name}"))
    if os.path.isdir(rules_dir):
        for fn in os.listdir(rules_dir):
            if fn.startswith(RULE_PREFIX) and fn.endswith(".md") and fn not in keep:
                out.append((os.path.join(rules_dir, fn), None, f"remove stale rule {fn}"))
    return out


def cmd_routes(args):
    root, brain = paths(args)
    st = get_state(brain)
    wired = st.get("wired", {}) if isinstance(st.get("wired"), dict) else {}
    changes = []
    for key in wired:
        agent, scope = key.split(":")
        t = _targets(agent, scope, root, os.path.expanduser("~"))
        if t["rules"]:
            changes += _rule_changes(brain, root, agent, t["rules"], False)
    say(f"routes: {len(changes)} change(s)")
    for path, _n, desc in changes:
        say(f"  {fwd(path)}: {desc}")
    if args.execute and changes:
        _apply(brain, changes, run_id(brain, "routes"))
        say("Applied.")
    elif changes:
        say("Dry run. Add --execute to apply.")


def cmd_index(args):
    _root, brain = paths(args)
    t0 = time.monotonic()
    hk = hook_module(brain)
    idx = hk.load_index()
    say(f"index: {len(idx)} pages, {len(hk.projects(idx))} projects, {time.monotonic() - t0:.1f} s "
        f"({fwd(hk.CACHE)})")


def cmd_projects(args):
    root, brain = paths(args)
    reg = registry(brain)
    say(f"{len(reg)} project(s) in {fwd(os.path.join(brain, 'projects'))}")
    for p in sorted(reg, key=lambda x: x["slug"]):
        where = ", ".join(("[in ROOT] " if inside(full, root) else "") + raw for raw, full in zip(p["paths"], p["resolved"]))
        say(f"- {p['slug']}: {p['title']} | names: {', '.join(p['names'])} | {where or 'no folder'} | {p['page']}"
            + (f" | {p['summary']}" if p.get("summary") else ""))


def cmd_find(args):
    """Ranked search over SQLite FTS5 + trigram cache (`tags`, `aliases`, `title`, `summary`, `norm_body`) + 1-hop leads."""
    _root, brain = paths(args)
    hk = hook_module(brain)
    idx = hk.load_index()
    vocab = hk.tag_vocab()
    ranked, neighbors = graph_engine.search_pages(
        brain, args.terms, idx=idx, tag_vocab_map=vocab, limit=args.limit,
        text_search=not args.no_text, db_path=hk.CACHE,
    )
    for rel in ranked:
        e = idx.get(rel, {})
        tags = ",".join(e.get("tags", []))
        say(f"{rel} — {e.get('summary') or e.get('title') or ''}" + (f" [{tags}]" if tags else ""))
    for n_rel, _sc, via_rel, _kind in neighbors:
        ne = idx.get(n_rel, {})
        say(f"  ↳ linked: {n_rel} — {ne.get('summary') or ne.get('title') or ''} (via {via_rel})")
    if not ranked:
        say("(nothing found)")


def cmd_where(args):
    """Canonical placement & grouping advisor before creating or updating pages (`Charter §1.3: One place per thing`)."""
    _root, brain = paths(args)
    hk = hook_module(brain)
    idx = hk.load_index()
    vocab = hk.tag_vocab()
    terms = [t for t in (args.terms or []) if str(t).strip()]

    if terms:
        hub_skip = {r for r in idx if graph_engine.is_folder_hub(r)}
        ranked, neighbors = graph_engine.search_pages(
            brain, terms, idx=idx, tag_vocab_map=vocab, skip_pages=hub_skip, limit=6, text_search=True, db_path=hk.CACHE
        )
        say("=== 1. EXISTING CANDIDATE PAGES (extend an existing page before creating a new one!) ===")
        if ranked:
            for rel in ranked:
                e = idx.get(rel, {})
                tags = ",".join(e.get("tags", []))
                say(f"  - {rel} — {e.get('summary') or e.get('title') or ''}" + (f" [{tags}]" if tags else ""))
            for n_rel, _sc, via_rel, _kind in neighbors[:3]:
                ne = idx.get(n_rel, {})
                say(f"    ↳ related: {n_rel} — {ne.get('summary') or ne.get('title') or ''} (via {via_rel})")
        else:
            say("  (no existing page matched — create a new canonical page in the matching group below)")

    say("=== 2. BRAIN GROUPS & CANONICAL FOLDERS (`brain/`) ===")
    areas_dir = os.path.join(brain, "areas")
    if os.path.isdir(areas_dir):
        area_subs = sorted(
            d for d in os.listdir(areas_dir)
            if os.path.isdir(os.path.join(areas_dir, d)) and not d.startswith(".")
        )
        for ad in area_subs:
            ar_readme = f"areas/{ad}/README.md"
            ar_sum = (idx.get(ar_readme, {}).get("summary") or "").strip()
            cnt = sum(1 for r in idx if r.startswith(f"areas/{ad}/") and r != ar_readme)
            say(f"  - areas/{ad}/ ({cnt} pages; hub: {ar_readme})" + (f" — {ar_sum}" if ar_sum else ""))
        flat_areas = sum(
            1 for r in idx
            if r.startswith("areas/") and r.count("/") == 1 and r != "areas/README.md"
        )
        if flat_areas or not area_subs:
            say(f"  - areas/<topic>.md ({flat_areas} flat pages; hub: areas/README.md)")
    std_top = {
        "areas", "people", "projects", "howto", "skills", "calendar", "self", "coach",
        "journal", "inbox", "_atlas", "_secrets", "_archive",
    }
    custom_tops = sorted(
        d for d in os.listdir(brain)
        if os.path.isdir(os.path.join(brain, d)) and not d.startswith((".", "_")) and d not in std_top
    )
    for cd in custom_tops:
        cd_readme = f"{cd}/README.md"
        cd_sum = (idx.get(cd_readme, {}).get("summary") or "").strip()
        cnt = sum(1 for r in idx if r.startswith(f"{cd}/") and r != cd_readme)
        say(f"  - {cd}/ ({cnt} pages; custom folder" + (f", hub: {cd_readme}" if cd_readme in idx else "") + ")"
            + (f" — {cd_sum}" if cd_sum else ""))
    say("  - people/<first-last>.md (hub: people/README.md) — one page per person")
    say("  - projects/<slug>/README.md (hub: projects/README.md) — undertakings with a goal or code repos")
    say("  - howto/<topic>.md (hub: howto/README.md; scripts: howto/scripts/) — rules, workflows, lessons, user scripts")
    say("  - skills/<name>/SKILL.md (hub: skills/README.md) — custom user skills & `triggers:` (survive /atlas-update)")
    say("  - calendar/README.md (`## Timeline` if dated, `## Open To-Dos` if undated) — tasks, deadlines, events")
    say("  - self/ (hub: self/README.md) | settings.md (rhythms/style) | _secrets/<topic>.env (credentials only)")
    say("=== 3. FILING CHECKLIST ===")
    say("  Frontmatter: `summary:` + `tags:` (from tags.md) + `verified: YYYY-MM-DD` (on facts) + link in folder `README.md`.")


def cmd_graph(args):
    """Show a page's outlinks, backlinks (with context & #anchor), and unlinked mentions."""
    _root, brain = paths(args)
    hk = hook_module(brain)
    idx = hk.load_index()
    info = graph_engine.inspect_page_graph(brain, args.page, idx=idx, db_path=hk.CACHE)
    if args.json:
        say(json.dumps(info, indent=2, ensure_ascii=False))
        if "error" in info:
            sys.exit(1)
        return
    if "error" in info:
        say(f"ERROR {info['error']}" + (f" (candidates: {', '.join(info['candidates'])})" if info.get("candidates") else ""))
        sys.exit(1)
    p = info["page"]
    say(f"Page: {p['rel']}" + (f" — {p['title']}" if p.get("title") else ""))
    if p.get("summary"):
        say(f"  summary: {p['summary']}")
    meta = []
    if p.get("tags"):
        meta.append(f"tags=[{', '.join(p['tags'])}]")
    if p.get("verified"):
        meta.append(f"verified={p['verified']}")
    if p.get("valid_until"):
        meta.append(f"valid_until={p['valid_until']}")
    if p.get("sources"):
        meta.append(f"sources={p['sources']}")
    if meta:
        say("  " + "  ".join(meta))
    say(f"Outlinks ({len(info['outlinks'])}):")
    for o in info["outlinks"]:
        anc = f"#{o['anchor']}" if o.get("anchor") else ""
        say(f"  - [{o['kind']}] {o['dst']}{anc}" + (f" — {o['summary']}" if o.get("summary") else ""))
    say(f"Backlinks ({len(info['backlinks'])}):")
    for b in info["backlinks"]:
        anc = f"#{b['anchor']}" if b.get("anchor") else ""
        say(f"  - [{b['kind']}] {b['src']}{anc}: {b['context']}")
    say(f"Unlinked Mentions ({len(info['unlinked_mentions'])}):")
    for u in info["unlinked_mentions"]:
        say(f"  - {u['src']}:{u['line']} (\"{u['matched']}\"): {u['context']}")


def cmd_context(args):
    """Assemble a token-budgeted Markdown context dossier (target page + top specificity-ranked neighbors)."""
    _root, brain = paths(args)
    hk = hook_module(brain)
    idx = hk.load_index()
    dossier = graph_engine.build_context_dossier(
        brain, args.target, hops=args.hops, budget=args.budget,
        tag_vocab_map=hk.tag_vocab(), idx=idx, db_path=hk.CACHE,
    )
    say(dossier.rstrip("\n"))


def cmd_link(args):
    """Retroactive wiki-linking for existing brains (`--scan`, `--journals`, `--related`, `--inline`, `--execute`)."""
    _root, brain = paths(args)
    hk = hook_module(brain)
    do_any = bool(args.journals or args.related or args.inline)
    if args.scan and not do_any or not do_any:
        scan = graph_engine.scan_retroactive_links(brain, idx=hk.load_index(), db_path=hk.CACHE)
        if args.json:
            say(json.dumps(scan, indent=2, ensure_ascii=False))
            return
        j_count = sum(len(v) for v in scan["journal_paths"].values())
        rel_cands = sum(1 for v in scan["mentions"].values() for h in v if not h["has_related"] and not h["has_body"])
        inl_cands = sum(1 for v in scan["mentions"].values() for h in v if not h["has_body"])
        say(f"link scan: {scan['lexicon_size']} canonical entities ({scan['ambiguous_skipped']} ambiguous skipped)")
        say(f"  journal paths ready to link: {j_count} across {len(scan['journal_paths'])} file(s)")
        for j_rel, hits in list(scan["journal_paths"].items())[:8]:
            say(f"    - {j_rel}: {', '.join(h['dst'] for h in hits[:4])}")
        say(f"  unlinked entity mentions: {inl_cands} inline / {rel_cands} frontmatter `related:` across {len(scan['mentions'])} page(s)")
        for s_rel, hits in list(scan["mentions"].items())[:12]:
            unlinked = [h for h in hits if not h["has_body"] and not h["has_related"]]
            if unlinked:
                say(f"    - {s_rel}: " + ", ".join(f"'{h['matched']}' -> {h['dst']}" for h in unlinked[:4]))
        say("Next: run `atlas.py link --journals --related --execute` (safe zero-prose-risk) or add `--inline`.")
        return

    res = graph_engine.apply_retroactive_links(
        brain, do_journals=args.journals, do_related=args.related, do_inline=args.inline,
        execute=args.execute, db_path=hk.CACHE,
    )
    if args.json:
        say(json.dumps(res, indent=2, ensure_ascii=False))
        return
    mode_lbl = "applied" if args.execute else "dry-run"
    say(f"link ({mode_lbl}): {res['files_changed']} file(s), {res['links_added']} link(s)")
    for act in res["actions"][:30]:
        say(f"  {act}")
    if not args.execute and res["files_changed"]:
        say("Dry run. Add --execute to write changes.")


def cmd_conflicts(args):
    """Manage & scan structured fact contradictions in `brain/_atlas/conflicts.json` (`list`, `add`, `resolve`, `scan`)."""
    _root, brain = paths(args)
    hk = hook_module(brain)
    cpath = hk.CONFLICTS_FILE
    if getattr(args, "scan", False) or args.action == "scan":
        from atlas_lib import consolidation_engine as _ce
        cands = _ce.scan_fact_conflicts(brain, limit=getattr(args, "limit", 50))
        recorded = []
        if getattr(args, "record", False) and cands:
            existing = graph_engine.open_conflicts(brain, cpath)
            existing_keys = {
                (tuple(sorted(str(p) for p in (e.get("pages") or []))), str(e.get("summary") or "").strip().lower())
                for e in existing
            }
            for cand in cands:
                pgs = [str(p) for p in (cand.get("pages") or [])]
                summ = str(cand.get("summary") or "").strip()
                key = (tuple(sorted(pgs)), summ.lower())
                if summ and key not in existing_keys:
                    recorded.append(graph_engine.add_conflict(brain, pgs, summ, conflicts_path=cpath))
                    existing_keys.add(key)
        if args.json:
            say(json.dumps(cands, indent=2, ensure_ascii=False))
        else:
            say(_ce.format_conflicts_scan_markdown(cands))
            if getattr(args, "record", False):
                say(f"\nRecorded {len(recorded)} new conflict(s) in _atlas/conflicts.json.")
        return
    if args.action == "add":
        if not args.summary:
            sys.exit("conflicts add requires --summary \"...\" (and optional --pages p1 p2)")
        entry = graph_engine.add_conflict(brain, args.pages or [], args.summary, conflicts_path=cpath)
        if args.json:
            say(json.dumps(entry, indent=2, ensure_ascii=False))
        else:
            pgs = ", ".join(entry.get("pages", []))
            say(f"[{entry['id']}] {entry['status']}: {entry['summary']}" + (f" ({pgs})" if pgs else ""))
        return
    if args.action == "resolve":
        cid = args.target_id or args.id
        if not cid:
            sys.exit("conflicts resolve requires a conflict ID (positional or --id)")
        resolved = graph_engine.resolve_conflict(brain, cid, resolution=args.resolution or "", conflicts_path=cpath)
        if not resolved:
            sys.exit(f"Conflict not found: {cid}")
        if args.json:
            say(json.dumps(resolved, indent=2, ensure_ascii=False))
        else:
            say(f"Resolved [{resolved['id']}]: {resolved['summary']}")
        return
    items = graph_engine.load_conflicts(brain, cpath) if args.all else graph_engine.open_conflicts(brain, cpath)
    if args.json:
        say(json.dumps(items, indent=2, ensure_ascii=False))
        return
    if not items:
        say("(no open conflicts)" if not args.all else "(no conflicts recorded)")
        return
    for it in items:
        pgs = ", ".join(it.get("pages", []))
        say(f"[{it.get('id')}] {it.get('status', 'open')}: {it.get('summary', '')}" + (f" ({pgs})" if pgs else ""))


def cmd_consolidate(args):
    """Build a 0-token episodic->semantic journal consolidation dossier."""
    _root, brain = paths(args)
    from atlas_lib import consolidation_engine as _ce
    dossier = _ce.build_consolidation_dossier(brain, days=getattr(args, "days", 30))
    if getattr(args, "json", False):
        say(json.dumps(dossier, indent=2, ensure_ascii=False))
        return
    say(_ce.format_consolidation_markdown(dossier))


def cmd_mcp_serve(args):
    """Run opt-in Pure-Stdlib JSON-RPC 2.0 MCP server over stdio."""
    root, brain = paths(args)
    from atlas_lib import mcp_server as _mcp
    rc = _mcp.serve_stdio(root, brain)
    sys.exit(int(rc or 0))


def cmd_inbox(args):
    """Pull mobile captures (WebDAV or HTTP relay) into `brain/inbox/` (dry-run by default)."""
    _root, brain = paths(args)
    from atlas_lib import inbox_bridge as _ib
    res = _ib.pull_inbox_captures(
        brain,
        source=getattr(args, "source", "auto"),
        url=getattr(args, "url", "") or "",
        token=getattr(args, "token", "") or "",
        user=getattr(args, "user", "") or "",
        password=getattr(args, "password", "") or "",
        execute=bool(getattr(args, "execute", False)),
        limit=getattr(args, "limit", 25),
        ack=bool(getattr(args, "ack", False)),
    )
    if getattr(args, "json", False):
        say(json.dumps(res, indent=2, ensure_ascii=False))
        sys.exit(0 if res.get("ok") else 1)
    mode_lbl = "applied" if not res.get("dry_run", True) else "dry-run"
    say(
        f"inbox pull ({mode_lbl}, source={res.get('source', 'unknown')}): "
        f"pulled={res.get('pulled', 0)}, skipped_dup={res.get('skipped_dup', 0)}, acked={res.get('acked', 0)}"
    )
    for fn in res.get("files") or []:
        say(f"  - {fn}")
    for err in res.get("errors") or []:
        say(f"  ERROR: {err}")
    if res.get("dry_run", True) and res.get("pulled", 0):
        say("Dry run. Add --execute to write pulled items into brain/inbox/.")
    sys.exit(0 if res.get("ok") else 1)


# ================================================================= probe

SAMPLES = {
    ("claude", "session"): {"hook_event_name": "SessionStart", "source": "startup", "session_id": "probe"},
    ("claude", "prompt"): {"hook_event_name": "UserPromptSubmit", "prompt": "probe: glossary", "session_id": "probe"},
    ("claude", "pre_tool_use"): {
        "hook_event_name": "PreToolUse",
        "tool_name": "Read",
        "tool_input": {"file_path": "brain/INDEX.md"},
        "session_id": "probe",
    },
    ("claude", "stop"): {"hook_event_name": "Stop", "stop_hook_active": True, "last_assistant_message": "Atlas: probe"},
    ("antigravity", "session"): {"conversationId": "probe", "workspacePaths": []},
    ("antigravity", "prompt"): {"conversationId": "probe", "invocationNum": 0, "lastUserInput": "probe: glossary"},
    ("antigravity", "pre_tool_use"): {
        "hookEventName": "PreToolUse",
        "conversationId": "probe",
        "toolCall": {"id": "probe-1", "name": "read_file", "args": {"Path": "brain/INDEX.md"}},
        "workspacePaths": [],
    },
    ("antigravity", "stop"): {"conversationId": "probe", "terminationReason": "ERROR", "fullyIdle": True},
}


def cmd_probe(args):
    root, brain = paths(args)
    user_home = os.path.abspath(os.path.expanduser(args.user_home or "~"))
    if args.agent:
        pairs = [(args.agent, args.scope)]
    else:
        wired = get_state(brain).get("wired", {})
        pairs = [tuple(k.split(":")) for k in wired if ":" in k] or [("claude", args.scope), ("antigravity", args.scope)]
    ok = True
    for agent, scope in pairs:
        t = _targets(agent, scope, root, user_home)
        cmds = {}
        if agent == "claude":
            settings = load_json(t["hooks"], {})
            for ev, he in (("session", "SessionStart"), ("prompt", "UserPromptSubmit"),
                           ("pre_tool_use", "PreToolUse"), ("stop", "Stop")):
                for e in settings.get("hooks", {}).get(he, []):
                    for h in e.get("hooks", []):
                        if "atlas_hook.py" in h.get("command", ""):
                            cmds[ev] = h["command"]
        else:
            hooks = load_json(t["hooks"], {}).get("atlas", {})
            for ev, he in (("session", "SessionStart"), ("prompt", "PreInvocation"),
                           ("pre_tool_use", "PreToolUse"), ("stop", "Stop")):
                for h in hooks.get(he, []):
                    if isinstance(h, dict) and h.get("command"):
                        cmds[ev] = h.get("command", "")
                    elif isinstance(h, dict) and isinstance(h.get("hooks"), list):
                        for sub_h in h["hooks"]:
                            if isinstance(sub_h, dict) and "atlas_hook.py" in sub_h.get("command", ""):
                                cmds[ev] = sub_h["command"]
        for ev in ("session", "prompt", "pre_tool_use", "stop"):
            cmd = cmds.get(ev)
            if not cmd:
                say(f"FAIL {agent}:{scope} {ev}: not registered in {fwd(t['hooks'])}")
                ok = False
                continue
            sample = dict(SAMPLES[(agent, ev)])
            sample["cwd" if agent == "claude" else "workspacePaths"] = fwd(root) if agent == "claude" else [fwd(root)]
            t0 = time.monotonic()
            try:
                res = subprocess.run(cmd, shell=True, input=json.dumps(sample).encode("utf-8"), capture_output=True,
                                     timeout=30, cwd=root, env=dict(os.environ, ATLAS_PROBE="1"))
            except subprocess.TimeoutExpired:
                say(f"FAIL {agent} {ev}: timeout")
                ok = False
                continue
            ms = int((time.monotonic() - t0) * 1000)
            raw_out = res.stdout or b""
            err = (res.stderr or b"").decode("utf-8", errors="replace").strip()
            parsed = None
            valid = (res.returncode == 0) and (not err)
            fail_why = []
            try:
                out = raw_out.decode("utf-8").strip()
            except UnicodeDecodeError as exc:
                out = raw_out.decode("utf-8", errors="replace").strip()
                valid = False
                fail_why.append(f"invalid UTF-8 on stdout: {exc}")
            if res.returncode != 0:
                fail_why.append(f"exit {res.returncode}")
            if err:
                fail_why.append(f"stderr: {err[:240]}")
            if out:
                try:
                    parsed = json.loads(out)
                except ValueError as exc:
                    valid = False
                    fail_why.append(f"invalid JSON: {exc}")
            if (agent, ev) in (("claude", "session"), ("antigravity", "session"), ("antigravity", "prompt")):
                decoded = json.dumps(parsed, ensure_ascii=False) if parsed is not None else out
                if "Atlas · ok" not in decoded:
                    valid = False
                    fail_why.append("missing 'Atlas · ok' banner")
            if (agent, ev) == ("antigravity", "pre_tool_use"):
                if not isinstance(parsed, dict) or parsed.get("decision") != "allow":
                    valid = False
                    fail_why.append("missing 'decision: allow' for benign PreToolUse probe")
            if ev == "pre_tool_use" and valid:
                charter_p = fwd(os.path.join(brain, "_atlas", "charter.md"))
                deny_sample = (
                    {"hookEventName": "PreToolUse", "conversationId": "probe",
                     "toolCall": {"id": "probe-deny", "name": "write_file", "args": {"Path": charter_p, "Content": "x"}},
                     "workspacePaths": [fwd(root)]}
                    if agent == "antigravity"
                    else {"hook_event_name": "PreToolUse", "tool_name": "Write",
                          "tool_input": {"file_path": charter_p, "content": "x"}, "cwd": fwd(root), "session_id": "probe"}
                )
                try:
                    dres = subprocess.run(cmd, shell=True, input=json.dumps(deny_sample).encode("utf-8"),
                                          capture_output=True, timeout=30, cwd=root, env=dict(os.environ, ATLAS_PROBE="1"))
                    draw = dres.stdout or b""
                    derr = (dres.stderr or b"").decode("utf-8", errors="replace").strip()
                    if dres.returncode != 0 or derr:
                        valid = False
                        fail_why.append(f"deny probe failed (exit {dres.returncode}): {derr[:160]}")
                    elif not draw.isascii():
                        valid = False
                        fail_why.append("deny probe emitted non-ASCII bytes (unsafe on Windows cp1252)")
                    else:
                        dp = json.loads(draw.decode("utf-8"))
                        dec_ok = (
                            (dp.get("decision") == "deny") if agent == "antigravity"
                            else (dp.get("hookSpecificOutput", {}).get("permissionDecision") == "deny")
                        )
                        if not dec_ok:
                            valid = False
                            fail_why.append("deny probe did not return deny for brain/_atlas/charter.md")
                except Exception as exc:
                    valid = False
                    fail_why.append(f"deny probe error: {exc}")
            ok &= valid
            detail = "" if valid else " -> " + ("; ".join(fail_why) or (out or err)[:300])
            say(f"{'OK  ' if valid else 'FAIL'} {agent}:{scope} {ev}: exit {res.returncode}, {ms} ms, "
                f"{len(out)} bytes{detail}")
    if getattr(args, "diagnose", False):
        _probe_diagnose(root, brain, user_home)
    sys.exit(0 if ok else 1)


def _probe_diagnose(root, brain, user_home):
    """Extended read-only diagnostics: hook fast-path & PreToolUse latency, git sync state, `.base/` integrity, `hook_errors.log`."""
    say("\n=== PROBE DIAGNOSE ===")
    # 1. Hook latency: invocationNum=0 (cold/probe), invocationNum=1 (fast-path), and pre_tool_use
    hook_py = os.path.join(brain, HOOK_REL)
    if os.path.isfile(hook_py):
        lat = {}
        for inv_n, env_extra in ((0, {"ATLAS_PROBE": "1"}), (1, {})):
            payload = json.dumps({"conversationId": "probe-diag", "invocationNum": inv_n, "lastUserInput": "hi", "workspacePaths": [fwd(root)]})
            env = dict(os.environ)
            env.pop("ATLAS_PROBE", None)
            env.update(env_extra)
            samples_ms = []
            for _ in range(3):
                t0 = time.perf_counter()
                subprocess.run([sys.executable, "-I", hook_py, "antigravity", "prompt"], input=payload,
                               capture_output=True, text=True, timeout=15, cwd=root, env=env)
                samples_ms.append((time.perf_counter() - t0) * 1000.0)
            samples_ms.sort()
            lat[inv_n] = samples_ms[len(samples_ms) // 2]
        ptu_payload = json.dumps({
            "hookEventName": "PreToolUse",
            "conversationId": "probe-diag",
            "toolCall": {"id": "diag-1", "name": "read_file", "args": {"Path": "brain/INDEX.md"}},
            "workspacePaths": [fwd(root)],
        })
        env_clean = dict(os.environ)
        env_clean.pop("ATLAS_PROBE", None)
        ptu_ms = []
        for _ in range(3):
            t0 = time.perf_counter()
            subprocess.run([sys.executable, "-I", hook_py, "antigravity", "pre_tool_use"], input=ptu_payload,
                           capture_output=True, text=True, timeout=15, cwd=root, env=env_clean)
            ptu_ms.append((time.perf_counter() - t0) * 1000.0)
        ptu_ms.sort()
        lat_ptu = ptu_ms[len(ptu_ms) // 2]
        say(
            f"Hook latency (median of 3): invocationNum=0 {lat[0]:.1f} ms | "
            f"invocationNum=1 (fast-path) {lat[1]:.1f} ms | pre_tool_use {lat_ptu:.1f} ms"
        )
    else:
        say(f"Hook latency: hook missing at {fwd(hook_py)}")

    # 2. Git sync status (plain text, read-only)
    git_dir = os.path.join(brain, ".git")
    if os.path.isdir(git_dir):
        br = _git(brain, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or "(detached)"
        rem = _git(brain, "remote", "get-url", "origin").stdout.strip()
        rem_disp = _redact_url(rem) if rem else "(no origin remote)"
        dirty_n = len([ln for ln in _git(brain, "status", "--porcelain").stdout.splitlines() if ln.strip()])
        ab = _git(brain, "rev-list", "--left-right", "--count", "HEAD...@{u}")
        if ab.returncode == 0 and len(ab.stdout.split()) == 2:
            ahead, behind = ab.stdout.split()
            ab_s = f"ahead={ahead}, behind={behind}"
        else:
            ab_s = "no upstream tracking branch"
        idx_lock = os.path.join(git_dir, "index.lock")
        lock_s = f", index.lock present ({int(time.time() - os.path.getmtime(idx_lock))}s)" if os.path.exists(idx_lock) else ""
        say(f"Git sync: branch={br}, remote={rem_disp}, {ab_s}, dirty={dirty_n}{lock_s}")
    else:
        say("Git sync: brain is not a Git repository")

    # 3. `_atlas/.base/` integrity
    atlas_dir = os.path.join(brain, "_atlas")
    from atlas_lib import cli_update as _cu
    base_dir = os.path.join(atlas_dir, _cu.BASE)
    if os.path.isdir(base_dir):
        cur_f = _cu._core_files(atlas_dir)
        base_f = _cu._core_files(base_dir)
        missing_base = sorted(k for k in cur_f if k not in base_f and not k.startswith("upgrades/"))
        drifted = sorted(k for k in cur_f if k in base_f and cur_f[k] != base_f[k])
        has_rb = os.path.isfile(os.path.join(base_dir, _cu.ROUTER_BASE))
        say(f".base/ integrity: {len(base_f)}/{len(cur_f)} base files, missing={len(missing_base)}, "
            f"local_drift={len(drifted)}, router_base={'ok' if has_rb else 'missing'}")
    else:
        say(".base/ integrity: missing (`_atlas/.base/` not found)")

    # 4. Recent hook_errors.log summary (7d)
    try:
        hk = hook_module(brain)
        groups = hk._parse_hook_error_groups(max_age_days=7.0)
    except Exception:
        groups = []
    if not groups:
        say("hook_errors.log (7d): clean (0 errors)")
    else:
        code_n = sum(g["count"] for g in groups if not g["is_timeout"])
        to_n = sum(g["count"] for g in groups if g["is_timeout"])
        top = "; ".join(f"{g['where']}:{g['exc_type']}({g['count']}x)" for g in groups[:4])
        say(f"hook_errors.log (7d): {code_n} code error(s), {to_n} timeout(s) -> {top}")


def cmd_trace(args):
    """0-token read-only hook debugger: routing, domain routers, capture signals, entity leads & FTS5 bm25 scores."""
    root, brain = paths(args)
    hk = hook_module(brain)
    prompt = " ".join(args.prompt or []).strip()
    cwd = os.path.abspath(os.path.expanduser(args.cwd)) if getattr(args, "cwd", None) else root
    idx = hk.load_index()

    explicit_atlas_cmd = bool(re.search(r"(?i)(?:^|\s)/atlas-[a-z-]+", prompt))
    routes = hk.route(prompt, cwd, idx)
    in_project = bool(routes) and not explicit_atlas_cmd
    route_items = [{"slug": p["slug"], "title": p["title"], "page": p["page"], "reason": why} for p, why in routes]
    if in_project:
        c_mode, c_why = None, ""
        mail_hit = False
        todo_hit = False
        close_hit = False
        ext_hits = []
    else:
        from atlas_lib import workout_dsl
        c_mode, c_why = workout_dsl.classify_coach_prompt(prompt)
        mail_hit = bool(hk.MAIL_RX.search(prompt))
        todo_hit = bool(hk.TODO_RX.search(prompt))
        close_hit = bool(hk.CLOSE_RX.search(prompt))
        ext_hits = [{"name": n, "page": rel, "cli": cmd} for n, rel, cmd in hk._detect_user_extensions(prompt)]

    do_not_store = bool(hk.SIGNAL_DO_NOT_STORE.search(prompt))
    sig_kind = ""
    if not do_not_store:
        if hk.SIGNAL_EXPLICIT.search(prompt):
            sig_kind = "explicit"
        elif hk.SIGNAL_CORRECTION.search(prompt):
            sig_kind = "correction"
        elif not in_project and hk.SIGNAL_FACT.search(prompt) and not hk.SIGNAL_META_SKIP.search(prompt):
            sig_kind = "fact"

    skip = {p["page"] for p, _ in routes}
    plain = re.sub(r"[A-Za-z]:[\\/][^\s\"'`]*|~?/[\w.-]+/[^\s\"'`]*", " ", prompt)
    leads_raw, _linked = (
        ([], [])
        if in_project or len(plain.strip()) < 3
        else graph_engine.compute_prompt_hints(
            brain, plain, idx, hk.tag_vocab(), graph_engine.build_entity_vocab(idx, skip), skip,
            max_hints=hk.MAX_HINTS, max_df_share=hk.MAX_DF_SHARE, db_path=hk.CACHE,
        )
    )
    leads = [{"rel": rel, "summary": summ, "terms": list(terms)} for rel, summ, terms in leads_raw]

    # Direct FTS5 bm25 query (strictly read-only, never mutates state.json)
    fts_hits = []
    tokens = [
        t for t in re.findall(r"[A-Za-z0-9ÄÖÜäöüß_-]{2,}", plain)
        if graph_engine.norm_text(t) not in graph_engine.PROMPT_STOPWORDS
    ][:8]
    if tokens:
        try:
            conn = graph_engine.open_graph_db(brain, db_path=hk.CACHE)
            try:
                q_parts = [f'"{t.replace(chr(34), "")}"' for t in tokens]
                fts_q = " OR ".join(q_parts)
                rows = conn.execute(
                    "SELECT rel, bm25(pages_fts, 10.0, 6.0, 5.0, 4.0, 1.0) AS score "
                    "FROM pages_fts WHERE pages_fts MATCH ? ORDER BY score LIMIT 8",
                    (fts_q,),
                ).fetchall()
                for r in rows:
                    rel_r = r["rel"]
                    fts_hits.append({
                        "rel": rel_r,
                        "bm25": round(float(r["score"]), 4),
                        "title": (idx.get(rel_r) or {}).get("title", ""),
                    })
            finally:
                conn.close()
        except Exception:
            fts_hits = []

    report = {
        "prompt": prompt,
        "cwd": fwd(cwd),
        "explicit_atlas_cmd": explicit_atlas_cmd,
        "in_project": in_project,
        "project_routes": route_items,
        "domain_routers": {
            "coach": {"mode": c_mode, "reason": c_why} if c_mode else None,
            "mail": mail_hit,
            "todo_calendar": todo_hit,
            "close": close_hit,
            "user_extensions": ext_hits,
        },
        "capture_signal": {"do_not_store": do_not_store, "kind": sig_kind},
        "entity_leads": leads,
        "fts5_scores": fts_hits,
    }
    if getattr(args, "json", False):
        say(json.dumps(report, indent=2, ensure_ascii=False))
        return
    say(f"=== ATLAS TRACE (read-only) ===")
    say(f"Prompt: {prompt!r} | cwd: {fwd(cwd)}")
    if route_items:
        p_note = " [suppressed by /atlas-*]" if explicit_atlas_cmd else ""
        say("Project routes: " + "; ".join(f"{r['slug']} ({r['reason']} -> {r['page']})" for r in route_items) + p_note)
    else:
        say("Project routes: (none)")
    doms = []
    if c_mode:
        doms.append(f"coach:{c_mode} ({c_why})")
    if mail_hit:
        doms.append("mail")
    if todo_hit:
        doms.append("todo/calendar")
    if close_hit:
        doms.append("close")
    for e in ext_hits:
        doms.append(f"ext:{e['name']} ({e['page']})")
    say("Domain routers: " + (", ".join(doms) if doms else ("(suppressed in project mode)" if in_project else "(none)")))
    sig_s = "do-not-store" if do_not_store else (sig_kind or "(none)")
    say(f"Capture signal: {sig_s}")
    if leads:
        say("Entity leads:")
        for ld in leads:
            say(f"  - {ld['rel']} [{', '.join(ld['terms'])}]" + (f" — {ld['summary']}" if ld["summary"] else ""))
    else:
        say("Entity leads: (none)")
    if fts_hits:
        say("FTS5 bm25 top matches:")
        for fh in fts_hits:
            say(f"  - {fh['rel']} (bm25={fh['bm25']:.4f})" + (f" — {fh['title']}" if fh["title"] else ""))
    else:
        say("FTS5 bm25 top matches: (none)")


def cmd_pulse(args):
    """Idempotent, fail-open, 0-token background/cron entry point (`warmup|coach-sync|cal-sync|mail-ingest|health-check`)."""
    root, brain = paths(args)
    hk = hook_module(brain)
    quiet = bool(getattr(args, "quiet", False))
    execute = bool(getattr(args, "execute", False))
    all_jobs = ("warmup", "coach-sync", "cal-sync", "mail-ingest", "health-check")
    if getattr(args, "all", False):
        jobs = list(all_jobs)
    elif getattr(args, "job", None):
        jobs = [args.job]
    else:
        jobs = ["warmup"]

    def _p(msg):
        if not quiet:
            say(msg)

    for job in jobs:
        try:
            if job == "warmup":
                pull_msg = hk.pull() if execute else "(dry-run)"
                idx = hk.load_index()
                _p(f"pulse warmup: index={len(idx)} page(s), pull={pull_msg or 'ok'}")
            elif job == "coach-sync":
                lock_p = os.path.join(brain, "_atlas", "cache", "warmup_coach_sync.lock")
                try:
                    from atlas_lib import coach_connectors as _cc, cli_coach as _cco
                    conn_s = _cc.connector_status_summary(brain)
                    has_src = bool(
                        conn_s.get("strava_connected")
                        or conn_s.get("google_health_connected")
                        or conn_s.get("garmin_connected")
                        or conn_s.get("intervals_connected")
                    )
                    if not has_src:
                        _p("pulse coach-sync: skipped (no coach connector configured)")
                    else:
                        cnt = _cco._coach_sync(root, brain, hk, days=30, execute=execute, quiet=True)
                        _p(f"pulse coach-sync ({'applied' if execute else 'dry-run'}): {cnt} activity/ies processed")
                finally:
                    try:
                        if os.path.isfile(lock_p):
                            os.remove(lock_p)
                    except OSError:
                        pass
            elif job == "cal-sync":
                from atlas_lib import cal_sync as _cs
                cs_ui = _cs.get_sync_ui_summary(brain)
                if not cs_ui.get("enabled"):
                    _p("pulse cal-sync: skipped (external calendar sync not enabled)")
                else:
                    sres = _cs.run_sync(brain, execute=execute)
                    if not sres.get("ok"):
                        _p(f"pulse cal-sync: note ({sres.get('error')})")
                    else:
                        if execute:
                            hk.load_index()
                        _p(
                            f"pulse cal-sync ({'applied' if execute else 'dry-run'}): "
                            f"pull +{sres['pulled_new']}/~{sres['pulled_updated']}/-{sres['pulled_cancelled']} | "
                            f"push +{sres['pushed_new']}/~{sres['pushed_updated']}/-{sres['pushed_deleted']} | "
                            f"conflicts={sres['open_conflicts']}"
                        )
            elif job == "mail-ingest":
                mail_env = os.path.join(brain, "_secrets", "mail.env")
                mail_py = os.path.join(TOOLS_DIR, "atlas_mail.py")
                if not (os.path.isfile(mail_env) and os.path.isfile(mail_py)):
                    _p("pulse mail-ingest: skipped (mail.env not configured)")
                else:
                    cmd = [sys.executable, "-I", "-B", mail_py, "--root", root, "ingest"]
                    if execute:
                        cmd.append("--execute")
                    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace")
                    first_ln = next((ln.strip() for ln in (res.stdout or res.stderr or "").splitlines() if ln.strip()), "done")
                    _p(f"pulse mail-ingest (exit {res.returncode}): {first_ln[:140]}")
            elif job == "health-check":
                idx = hk.load_index()
                errs = hk._parse_hook_error_groups(max_age_days=1.0)
                code_errs = sum(g["count"] for g in errs if not g["is_timeout"])
                dirty_n = len([ln for ln in _git(brain, "status", "--porcelain").stdout.splitlines() if ln.strip()]) if os.path.isdir(os.path.join(brain, ".git")) else 0
                from atlas_lib import cal_sync as _cs, coach_connectors as _cc
                cs_ui = _cs.get_sync_ui_summary(brain)
                confs = int(cs_ui.get("open_conflicts") or 0)
                gh_renew = _cc.google_health_token_status(brain).get("needs_renew", False)
                _p(f"pulse health-check: pages={len(idx)}, hook_errors_24h={code_errs}, git_dirty={dirty_n}, "
                   f"cal_conflicts={confs}, google_health_renew={gh_renew}")
        except Exception as exc:
            _p(f"pulse {job}: fail-open ({type(exc).__name__}: {exc})")


# ================================================================= check

LINK_RX = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
TICK_RX = re.compile(r"`((?:areas|projects|people|howto|journal|inbox|self|skills|calendar|coach|_atlas)/[^`\s]+\.md)`")
HUB_SKIP = ("journal/", "inbox/", "skills/", "_archive/", "_secrets/", "_atlas/")


def _pages(brain):
    out = []
    for dp, dns, fns in os.walk(brain):
        dns[:] = [d for d in dns if d not in (".git", "_secrets", "_archive", "node_modules") and not d.startswith(".")]
        for fn in fns:
            if fn.lower().endswith(".md"):
                out.append(os.path.join(dp, fn))
    return out


def cmd_check(args):
    root, brain = paths(args)
    errors, warns, infos = [], [], []

    def size(rel):
        p = os.path.join(brain, rel)
        return len(read(p).encode("utf-8")) if os.path.isfile(p) else None

    rs = size("ROUTER.md")
    if rs is None:
        errors.append("ROUTER.md missing")
    else:
        (errors if rs > LIMITS["router_max"] else warns if rs > LIMITS["router_warn"] else infos).append(
            f"router {rs} bytes, loads into every chat (aim < {LIMITS['router_warn']}, limit {LIMITS['router_max']})")
        if "atlas:core:start" not in read(os.path.join(brain, "ROUTER.md")):
            warns.append("router: core markers missing (<!-- atlas:core:start/end -->)")
    ix = size("INDEX.md")
    if ix is None:
        errors.append("INDEX.md missing")
    elif ix > LIMITS["index_warn"]:
        warns.append(f"INDEX.md {ix} bytes: move detail into the folder READMEs (aim < {LIMITS['index_warn']})")
    memf = os.path.join(brain, "_atlas", "memory", "MEMORY.md")
    if os.path.isfile(memf):
        n = len(read(memf).splitlines())
        if n > LIMITS["memory_lines"]:
            warns.append(f"MEMORY.md has {n} lines (loads into every Claude chat): move lessons to howto/, "
                         f"keep < {LIMITS['memory_lines']}")
    desc = 0
    skill_desc_sizes = []
    for name, folder in _skills(brain):
        fm_sk = frontmatter.parse_frontmatter(read(os.path.join(folder, "SKILL.md")))
        raw_d = fm_sk.get("description")
        d_str = " ".join(raw_d) if isinstance(raw_d, list) else str(raw_d or "")
        d_len = len(d_str)
        desc += d_len
        skill_desc_sizes.append((name, d_len))
    if desc > LIMITS["skills_desc"]:
        warns.append(f"skill descriptions total {desc} chars (listed in every chat; aim < {LIMITS['skills_desc']})")
    for name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
        if os.path.exists(os.path.join(brain, name)):
            warns.append(f"brain/{name} exists: agents load it natively, the router would load twice")
    pages = _pages(brain)
    rels = {fwd(os.path.relpath(p, brain)): p for p in pages}
    hk = hook_module(brain)
    idx = hk.load_index()
    gcheck = graph_engine.validate_and_analyze_brain(brain, root, rels, idx=idx, db_path=hk.CACHE)
    graph = gcheck["graph"]
    broken = gcheck["broken"]
    fixes = gcheck["fixes"]
    if broken:
        warns.append(f"{len(broken)} broken link(s):\n    " + "\n    ".join(broken[:30]))
    if gcheck["broken_anchors"]:
        warns.append(f"{len(gcheck['broken_anchors'])} broken #section anchor(s):\n    "
                     + "\n    ".join(gcheck["broken_anchors"][:20]))
    if gcheck["ambiguous_wikilinks"]:
        warns.append(f"{len(gcheck['ambiguous_wikilinks'])} ambiguous [[wikilink]](s):\n    "
                     + "\n    ".join(gcheck["ambiguous_wikilinks"][:20]))
    if gcheck["missing_sources"]:
        warns.append(f"{len(gcheck['missing_sources'])} missing local file(s) in `sources:`:\n    "
                     + "\n    ".join(gcheck["missing_sources"][:20]))
    if gcheck["wikilink_count"]:
        infos.append(f"{gcheck['wikilink_count']} [[wikilink]](s) in {len(gcheck['wikilink_files'])} page(s) ready "
                     "to compile (check --fix)")
    if gcheck["isolated"]:
        infos.append(f"{len(gcheck['isolated'])} horizontally isolated leaf page(s) (0 body/related wiki edges; "
                     "run `atlas.py link --scan`)")
    if gcheck["stale_verified"]:
        infos.append(f"{len(gcheck['stale_verified'])} page(s) with `verified:` older than 365 days: "
                     + ", ".join(gcheck["stale_verified"][:8]))
    today_chk = dt.date.today()
    expiring_valid = []
    for r_chk, e_chk in sorted(idx.items()):
        vu = str(e_chk.get("valid_until") or "").strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}$", vu):
            try:
                rem_d = (dt.date.fromisoformat(vu) - today_chk).days
                if rem_d < 0:
                    expiring_valid.append(f"{r_chk} (expired {vu})")
                elif rem_d <= 60:
                    expiring_valid.append(f"{r_chk} (valid_until {vu}, in {rem_d}d)")
            except ValueError:
                pass
    if expiring_valid:
        infos.append(f"{len(expiring_valid)} page(s) with expired or upcoming `valid_until:`: "
                     + ", ".join(expiring_valid[:8]))
    seen, todo = set(), [r for r in ("ROUTER.md", "INDEX.md") if r in graph]
    while todo:
        r = todo.pop()
        if r in seen:
            continue
        seen.add(r)
        todo += [t for t in graph.get(r, ()) if t not in seen]
        if r.endswith("README.md"):  # a folder index covers its folder's pages
            folder = os.path.dirname(r)
            todo += [x for x in graph if os.path.dirname(x) == folder and x not in seen]
    reg = hk.projects(idx)
    reg_pages = {p["page"] for p in reg}
    orphans = [r for r in rels if r not in seen and r not in reg_pages and not r.startswith(HUB_SKIP) and "/" in r]
    if orphans:
        warns.append(f"{len(orphans)} page(s) not reachable from INDEX.md:\n    " + "\n    ".join(sorted(orphans)[:30]))
    by_hash = {}
    for rel, p in rels.items():
        if not rel.startswith("_atlas/"):
            by_hash.setdefault(hashlib.sha256(read(p).strip().encode("utf-8")).hexdigest(), []).append(rel)
    dups = [v for v in by_hash.values() if len(v) > 1]
    if dups:
        warns.append("identical pages: " + "; ".join(" = ".join(v) for v in dups[:10]))
    # Tags and summaries (D22): every content page carries `summary:` and `tags:` from brain/tags.md.
    vocab = hk.tag_vocab()
    canon = {s: t for t, syns in vocab.items() for s in syns}
    content = [r for r in idx if graph_engine.is_user_knowledge_rel(r)
               and not r.endswith("README.md")]
    no_sum = [r for r in content if not idx[r].get("summary")]
    no_tag = [r for r in content if not idx[r].get("tags")]
    unknown, synonyms, usage = {}, {}, {}
    for r, e in idx.items():
        for t in e.get("tags", []):
            usage[t] = usage.get(t, 0) + 1
            if t in canon:
                synonyms.setdefault(r, []).append((t, canon[t]))
            elif vocab and t not in vocab:
                unknown.setdefault(t, []).append(r)
    if no_sum:
        warns.append(f"{len(no_sum)} page(s) without `summary:` (search reads summaries first): " + ", ".join(no_sum[:8]))
    if no_tag:
        warns.append(f"{len(no_tag)} page(s) without `tags:`: " + ", ".join(no_tag[:8]))
    if unknown:
        warns.append("tags not in tags.md (add them there or use an existing one): "
                     + "; ".join(f"{t} ({len(v)})" for t, v in list(unknown.items())[:15]))
    if synonyms:
        warns.append(f"{len(synonyms)} page(s) use a synonym instead of the tag (check --fix normalises them)")
    lonely = sorted(t for t, n in usage.items() if n == 1 and t in vocab)
    if lonely:
        infos.append("tags used by one page only (merge?): " + ", ".join(lonely[:15]))
    st0 = get_state(brain)
    if st0.get("wired") and st0.get("last_hook_run"):
        age_f = _age_days(st0["last_hook_run"])
        if age_f is not None and age_f > 3:
            warns.append(f"session hook last ran {int(age_f)} days ago: are the hooks still firing? (/atlas-update heals)")
    try:
        err_groups = hk._parse_hook_error_groups(max_age_days=7.0)
    except Exception:
        err_groups = []
    if err_groups:
        code_errs = [g for g in err_groups if not g["is_timeout"]]
        timeout_errs = [g for g in err_groups if g["is_timeout"]]
        if code_errs:
            total_c = sum(g["count"] for g in code_errs)
            top_c = ", ".join(f"{g['where']}: {g['exc_type']} ({g['count']}x)" for g in code_errs[:3])
            warns.append(f"hook_errors.log: {total_c} hook error(s) in last 7d: {top_c}")
        if timeout_errs:
            total_t = sum(g["count"] for g in timeout_errs)
            top_t = ", ".join(f"{g['where']}: {g['exc_type']} ({g['count']}x)" for g in timeout_errs[:3])
            (warns if total_t >= 3 else infos).append(
                f"hook_errors.log: {total_t} hook timeout(s) in last 7d: {top_t}"
            )
    sset = hk.settings()
    allowed = {
        "briefing": {"daily", "weekly", "off"},
        "questions": {"per-briefing", "evening-3", "weekly-session", "off"},
        "reminder": {"signals", "every-turn", "rare"},
        "daily_log": {"on", "off"},
        "overdue_todo_policy": {"brief_propose", "manual", "rollover_today", "rollover_next_free", "prompt", "off"},
        "require_todo_date": {"true", "false"},
        "briefing_user_markdown": {"true", "false"},
    }
    bad = [
        f"{k}={sset.get(k)}"
        for k, ok in allowed.items()
        if str(sset.get(k, "")).strip().lower() not in ok
    ]
    md = hk._int(sset.get("maintenance_days"), -1)
    if not 7 <= md <= 30:
        bad.append(f"maintenance_days={sset.get('maintenance_days')} (7-30)")
    if bad:
        warns.append("settings.md has invalid values (defaults apply): " + ", ".join(bad))
    names, missing = {}, []
    for p in reg:
        for nm in p["names"]:
            names.setdefault(nm.lower(), set()).add(p["slug"])
        missing += [f"{p['slug']} ({raw})" for raw, x in zip(p["paths"], p["resolved"]) if not os.path.isdir(x)]
    if missing:
        warns.append(f"{len(missing)} project folder(s) not found (moved? update `path:`): " + ", ".join(missing[:10])
                     + (" …" if len(missing) > 10 else ""))
    clash = {k: v for k, v in names.items() if len(v) > 1}
    if clash:
        warns.append("ambiguous project names (routing must ask): " +
                     "; ".join(f"{k} -> {', '.join(sorted(v))}" for k, v in list(clash.items())[:10]))
    infos.append(f"{len(reg)} project(s) in the registry")
    gi = os.path.join(brain, ".gitignore")
    if not os.path.isfile(gi) or "_secrets/" not in read(gi):
        errors.append(".gitignore does not exclude _secrets/")
    if os.path.isdir(os.path.join(brain, ".git")):
        tracked = _git(brain, "ls-files", "_secrets").stdout.split()
        if tracked:
            errors.append(f"_secrets/ is tracked by Git ({len(tracked)} files): run git rm --cached -r _secrets")
        leaks = []
        for rel in _git(brain, "ls-files").stdout.splitlines():
            rel = rel.strip()
            if not rel or rel.startswith(("_atlas/", "_secrets/", "_archive/")):
                continue
            p = os.path.join(brain, rel)
            if not os.path.isfile(p):
                continue
            try:
                if os.path.getsize(p) > 2 * 1024 * 1024:
                    continue
                with open(p, "rb") as fh:
                    if b"\x00" in fh.read(4096):
                        continue
                text_f = read(p)
            except OSError:
                continue
            for i, line in enumerate(text_f.splitlines(), 1):
                if _line_has_possible_secret(line, rel):
                    leaks.append(f"{rel}:{i}")
        if leaks:
            warns.append("possible credentials outside _secrets/ (they would be pushed): " + ", ".join(leaks[:20]))
        if _git(brain, "status", "--porcelain").stdout.strip():
            infos.append("uncommitted changes (the stop hook commits them)")
        st = get_state(brain)
        if not _git(brain, "remote").stdout.strip():
            warns.append("no Git remote: the brain has no off-site backup (charter §6)")
        else:
            last = st.get("last_push")
            age_p = _age_days(last) if last else None
            if age_p is None or age_p > 7:
                warns.append(f"last successful push: {'never' if age_p is None else f'{int(age_p)} days ago'}")
    else:
        errors.append("brain is not a Git repository")
    if CLOUD.search(root):
        errors.append("ROOT is inside a cloud-sync folder (charter §6)")
    st = get_state(brain)
    wired = st.get("wired", {}) if isinstance(st.get("wired"), dict) else {}
    for key, info in wired.items():
        try:
            text = read(info["hooks"])
        except OSError:
            text = ""
        if "atlas_hook.py" not in text:
            errors.append(f"{key}: Atlas hooks not registered in {info['hooks']}")
        if info.get("python") and not os.path.exists(info["python"]):
            errors.append(f"{key}: hook interpreter {info['python']} not found")
    if not wired:
        warns.append("no agent wired (atlas.py wire); without hooks Atlas runs in rule mode")
    upd = hk.last_mark("update-check")
    if not upd:
        warns.append("/atlas-update never ran (no `atlas: update-check` commit)")
    elif (hk._age_days(upd[0]) or 0) > 30:
        warns.append(f"last /atlas-update check {int(hk._age_days(upd[0]))} days ago")
    from atlas_lib import cli_cal as _ccal
    overdue = [d for d in _ccal._deadlines(brain, 0) if d[1] < 0]
    if overdue:
        warns.append(f"{len(overdue)} overdue deadline(s): " + "; ".join(f"{d[0]} {d[2]} [{d[3]}]" for d in overdue[:5]))
    try:
        from atlas_lib import gcal_provider as _gp
        for w_oauth in _gp.check_oauth_expiry_warnings(brain, warn_after_days=5, max_days=7):
            warns.append(w_oauth)
    except Exception:
        pass
    for title, items in (("ERROR", errors), ("WARN", warns), ("INFO", infos)):
        for it in items:
            say(f"{title:5} {it}")
    if getattr(args, "tokens", False):
        router_txt = read(os.path.join(brain, "ROUTER.md")) if rs is not None else ""
        from atlas_lib import cli_update as _cu
        r_core = _cu._router_core(router_txt) or ""
        r_core_b = len(r_core.encode("utf-8"))
        r_pers_b = max(0, (rs or 0) - r_core_b)
        mem_b = len(read(memf).encode("utf-8")) if os.path.isfile(memf) else 0
        mem_ln = len(read(memf).splitlines()) if os.path.isfile(memf) else 0
        # Read-only estimate of Turn-1 hook injection (temporarily enable PROBE so zero state changes occur)
        t1_b = 0
        old_probe = getattr(hk, "PROBE", False)
        try:
            hk.PROBE = True
            t1_b = len(hk.session_text(root, "check-tokens", skip_pull=True).encode("utf-8"))
        except Exception:
            t1_b = 0
        finally:
            hk.PROBE = old_probe
        always_b = (rs or 0) + desc + mem_b
        say("=== TOKEN BUDGET BREAKDOWN (~4 bytes/token) ===")
        say(f"  ROUTER.md: {rs or 0} B (~{(rs or 0) // 4} tok) | core={r_core_b} B, personal={r_pers_b} B")
        say(f"  Skill descriptions ({len(skill_desc_sizes)}): {desc} chars (~{desc // 4} tok; limit {LIMITS['skills_desc']})")
        top_sk = sorted(skill_desc_sizes, key=lambda kv: (-kv[1], kv[0]))[:5]
        if top_sk:
            say("    top skills: " + ", ".join(f"{nm}={ln}c" for nm, ln in top_sk))
        say(f"  MEMORY.md: {mem_ln} lines, {mem_b} B (~{mem_b // 4} tok)")
        say(f"  INDEX.md:  {ix or 0} B (~{(ix or 0) // 4} tok)")
        say(f"  Always-loaded overhead: ~{always_b} B (~{always_b // 4} tok) | Est. Turn-1 hook injection: {t1_b} B (~{t1_b // 4} tok)")
    say(f"check: {len(errors)} error(s), {len(warns)} warning(s), {len(pages)} pages")
    if args.fix:
        _check_fix(args, root, brain, fixes, synonyms, gcheck["wikilink_files"])
    sys.exit(1 if errors else 0)


def _check_fix(args, root, brain, link_fixes, synonyms, wikilink_files=None):
    """Mechanical repairs only (0 tokens): [[wikilink]] compilation, moved-page links, tag synonyms -> tag, cache, routes."""
    done = []
    for rel, (compiled_text, n_comp) in (wikilink_files or {}).items():
        p = os.path.join(brain, rel)
        write(p, compiled_text)
        done.append(f"wikilinks in {rel}: {n_comp}")
    for rel, pairs in link_fixes.items():
        p = os.path.join(brain, rel)
        text = read(p)
        for old, new in pairs:
            text = text.replace(f"]({old})", f"]({new})").replace(f"]({old}#", f"]({new}#")
        write(p, text)
        done.append(f"links in {rel}: {len(pairs)}")
    for rel, pairs in synonyms.items():
        p = os.path.join(brain, rel)
        text = read(p)
        new_text, changed_pairs = graph_engine.normalize_frontmatter_tags(text, dict(pairs))
        if changed_pairs:
            write(p, new_text)
            done.append(f"tags in {rel}: " + ", ".join(f"{s}->{t}" for s, t in changed_pairs))
    hook_module(brain).load_index()
    st = get_state(brain)
    wired = st.get("wired", {}) if isinstance(st.get("wired"), dict) else {}
    changes = []
    for key in wired:
        agent, scope = key.split(":")
        t = _targets(agent, scope, root, os.path.expanduser("~"))
        if t["rules"]:
            changes += _rule_changes(brain, root, agent, t["rules"], False)
    if changes:
        _apply(brain, changes, run_id(brain, "routes"))
        done.append(f"project rules: {len(changes)}")
    say("fix: " + ("; ".join(done) if done else "nothing mechanical to fix"))




# ================================================================= inventory

SKIP_NAMES = {"node_modules", "__pycache__", ".venv", "venv", "site-packages", ".cache", ".npm", ".gradle", ".m2",
              ".cargo", ".rustup", "$recycle.bin", ".trash", "system volume information", ".nuget", ".vscode-server",
              ".pyenv", ".conda", "anaconda3", "miniconda3", ".docker", ".android", ".dotnet", ".pytest_cache"}
APPDATA_NAMES = {"appdata", "library", ".config", ".local", "application data", "local settings"}
CRED_NAMES = {".ssh", ".gnupg", ".password-store", "keychains", ".aws", ".azure", ".kube"}
AGENT_FILES = {"claude.md", "agents.md", "gemini.md", ".cursorrules", ".windsurfrules", "copilot-instructions.md"}
AGENT_DIRS = {".claude", ".agents", ".agent", ".cursor", ".windsurf", ".gemini", ".codex", ".continue", ".aider"}
DOC_EXT = {".pdf", ".doc", ".docx", ".odt", ".xls", ".xlsx", ".ods", ".csv", ".ppt", ".pptx", ".txt", ".md", ".rtf"}
MEDIA_EXT = {".jpg", ".jpeg", ".png", ".heic", ".gif", ".mp4", ".mov", ".mp3", ".m4a", ".wav", ".webp"}


def _redact_url(url):
    return re.sub(r"(https?://)[^/@\s]+@", r"\1<redacted>@", url)


def _repo_remote(path):
    try:
        text = read(os.path.join(path, ".git", "config"), 20000)
    except OSError:
        return ""
    m = re.search(r'\[remote "origin"\][^\[]*?url\s*=\s*(\S+)', text)
    return _redact_url(m.group(1)) if m else ""


def _run(cmd, timeout=20):
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace",
                             shell=isinstance(cmd, str))
        return res.stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _programs():
    names = set()
    if os.name == "nt":
        try:
            import winreg
            roots = [(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
                     (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
                     (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall")]
            for hive, path in roots:
                try:
                    key = winreg.OpenKey(hive, path)
                except OSError:
                    continue
                for i in range(winreg.QueryInfoKey(key)[0]):
                    try:
                        sub = winreg.OpenKey(key, winreg.EnumKey(key, i))
                        names.add(str(winreg.QueryValueEx(sub, "DisplayName")[0]).strip())
                    except OSError:
                        continue
        except ImportError:
            pass
    elif sys.platform == "darwin":
        for base in ("/Applications", os.path.expanduser("~/Applications")):
            if os.path.isdir(base):
                names |= {n[:-4] for n in os.listdir(base) if n.endswith(".app")}
    else:
        out = _run(["dpkg-query", "-W", "-f", "${binary:Package}\n"]) or _run(["rpm", "-qa"])
        names |= {l.strip() for l in out.splitlines() if l.strip()}
        for base in ("/usr/share/applications", os.path.expanduser("~/.local/share/applications")):
            if os.path.isdir(base):
                names |= {n[:-8] for n in os.listdir(base) if n.endswith(".desktop")}
    return sorted(n for n in names if n)


def _autostart():
    out = []
    if os.name == "nt":
        try:
            import winreg
            for hive, label in ((winreg.HKEY_CURRENT_USER, "HKCU"), (winreg.HKEY_LOCAL_MACHINE, "HKLM")):
                try:
                    key = winreg.OpenKey(hive, r"Software\Microsoft\Windows\CurrentVersion\Run")
                except OSError:
                    continue
                for i in range(winreg.QueryInfoKey(key)[1]):
                    out.append(f"{label} Run: {winreg.EnumValue(key, i)[0]}")
        except ImportError:
            pass
        sf = os.path.expandvars(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup")
        if os.path.isdir(sf):
            out += [f"Startup folder: {n}" for n in os.listdir(sf)]
    elif sys.platform == "darwin":
        for base in (os.path.expanduser("~/Library/LaunchAgents"), "/Library/LaunchAgents"):
            if os.path.isdir(base):
                out += [f"LaunchAgent: {n}" for n in os.listdir(base)]
    else:
        base = os.path.expanduser("~/.config/autostart")
        if os.path.isdir(base):
            out += [f"autostart: {n}" for n in os.listdir(base)]
    return sorted(out)


def _network():
    if os.name == "nt":
        text = _run(["ipconfig", "/all"])
        wlan = _run(["netsh", "wlan", "show", "profiles"])
        profiles = re.findall(r":\s*(.+)$", "\n".join(l for l in wlan.splitlines() if "All User Profile" in l
                                                      or "Profil für alle Benutzer" in l), re.M)
        return {"config": text[:20000], "wifi_profiles": [p.strip() for p in profiles]}
    text = _run(["ip", "addr"]) or _run(["ifconfig"])
    return {"config": text[:20000], "wifi_profiles": []}


def _agent_homes(user_home):
    out = {}
    for d in sorted(AGENT_DIRS):
        p = os.path.join(user_home, d)
        if not os.path.isdir(p):
            continue
        items = []
        for dp, dns, fns in os.walk(p):
            dns[:] = [x for x in dns if x not in ("cache", "statsig", "shell-snapshots", "todos", "node_modules",
                                                   "file-history", "plugins", "brain", "debug", "telemetry")]
            if os.path.relpath(dp, p).count(os.sep) > 4:
                dns[:] = []
            for fn in fns:
                low = fn.lower()
                if low.endswith((".md", ".json", ".mdc")) and not any(w in low for w in ("credential", "token", "auth")):
                    items.append(fwd(os.path.relpath(os.path.join(dp, fn), user_home)))
        out[d] = items[:400]
    return out


def cmd_inventory(args):
    root = os.path.abspath(os.path.expanduser(args.scan or "~"))
    user_home = os.path.expanduser("~")
    outdir = os.path.abspath(args.out)
    os.makedirs(outdir, exist_ok=True)
    deadline = time.monotonic() + args.budget
    folders, repos, vaults, agent_files, env_files, cloud, creds, skipped = {}, [], [], [], [], [], [], []
    truncated = False

    def walk(path, depth, top):
        nonlocal truncated
        if time.monotonic() > deadline:
            truncated = True
            return
        try:
            entries = list(os.scandir(path))
        except OSError:
            return
        names = {e.name.lower() for e in entries}
        if ".git" in names and depth > 0:
            repos.append({"path": fwd(path), "remote": _repo_remote(path)})
        if ".obsidian" in names:
            vaults.append({"path": fwd(path), "kind": "obsidian"})
        if "logseq" in names and "pages" in names:
            vaults.append({"path": fwd(path), "kind": "logseq"})
        for e in entries:
            low = e.name.lower()
            try:
                if e.is_symlink():
                    continue
                if e.is_dir():
                    full = e.path
                    if low in CRED_NAMES:
                        creds.append({"path": fwd(full)})
                        continue
                    if CLOUD.search(e.name):
                        cloud.append(fwd(full))
                    if low in AGENT_DIRS:
                        agent_files.append(fwd(full) + "/")
                        if depth == 0 and os.path.normcase(os.path.abspath(path)) == \
                                os.path.normcase(os.path.abspath(user_home)):
                            continue  # covered by _agent_homes
                    if low in SKIP_NAMES or low == ".git" or (depth <= 1 and low in APPDATA_NAMES):
                        skipped.append(fwd(full))
                        continue
                    walk(full, depth + 1, top or e.name)
                elif e.is_file():
                    if low in AGENT_FILES:
                        agent_files.append(fwd(e.path))
                    if low == ".env" or low.startswith(".env."):
                        env_files.append(fwd(e.path))
                    st = e.stat()
                    key = top or "(root files)"
                    if depth >= 2 and top:
                        key = top + "/" + fwd(os.path.relpath(path, os.path.join(root, top))).split("/")[0]
                    f = folders.setdefault(key, {"files": 0, "bytes": 0, "docs": 0, "media": 0, "ext": {},
                                                 "newest": 0})
                    ext = os.path.splitext(low)[1]
                    f["files"] += 1
                    f["bytes"] += st.st_size
                    f["docs"] += ext in DOC_EXT
                    f["media"] += ext in MEDIA_EXT
                    f["ext"][ext] = f["ext"].get(ext, 0) + 1
                    f["newest"] = max(f["newest"], st.st_mtime)
            except OSError:
                continue

    walk(root, 0, "")
    system = {"os": platform.platform(), "machine": platform.machine(), "hostname": platform.node(),
              "user": os.environ.get("USERNAME") or os.environ.get("USER", ""), "python": sys.version.split()[0],
              "git": _run(["git", "--version"]).strip(), "shell": os.environ.get("SHELL") or os.environ.get("ComSpec", ""),
              "env_var_names": sorted(os.environ.keys())}
    data = {"created": now_iso(), "root": fwd(root), "truncated_by_time_budget": truncated, "system": system,
            "programs": _programs(), "autostart": _autostart(), "network": _network(),
            "agent_homes": _agent_homes(user_home), "agent_files": sorted(set(agent_files)), "repos": repos,
            "vaults": vaults, "env_files": env_files, "cloud_sync_folders": sorted(set(cloud)),
            "credential_stores_not_opened": creds, "skipped": skipped[:500], "folders": folders}
    dump_json(os.path.join(outdir, "inventory.json"), data)
    md = [f"# Inventory {data['created']}", "", f"Scanned: `{data['root']}` · OS: {system['os']} · "
          f"time budget hit: {truncated}", "", "## Folders (largest first)", "",
          "| Folder | Files | MB | Docs | Media | Top types | Newest |", "|---|---|---|---|---|---|---|"]
    for k, f in sorted(folders.items(), key=lambda kv: -kv[1]["bytes"])[:80]:
        top = ", ".join(f"{e or '(none)'}:{n}" for e, n in sorted(f["ext"].items(), key=lambda x: -x[1])[:4])
        newest = dt.datetime.fromtimestamp(f["newest"]).date().isoformat() if f["newest"] else ""
        md.append(f"| {k} | {f['files']} | {f['bytes'] / 1e6:.1f} | {f['docs']} | {f['media']} | {top} | {newest} |")
    md += ["", f"## Git repositories ({len(repos)})", ""] + [f"- `{r['path']}` {r['remote']}" for r in repos]
    md += ["", f"## Note vaults ({len(vaults)})", ""] + [f"- {v['kind']}: `{v['path']}`" for v in vaults]
    md += ["", "## Agent files and folders", ""] + [f"- `{a}`" for a in data["agent_files"][:200]]
    md += ["", "## Cloud-sync folders (never move into or out of these)", ""] + [f"- `{c}`" for c in data["cloud_sync_folders"]]
    md += ["", "## Credential stores (not opened)", ""] + [f"- `{c['path']}`" for c in creds]
    md += ["", f"## .env files (not read): {len(env_files)}", ""] + [f"- `{e}`" for e in env_files[:50]]
    md += ["", f"## Programs: {len(data['programs'])}", "", ", ".join(data["programs"][:400])]
    md += ["", "## Autostart", ""] + [f"- {a}" for a in data["autostart"]]
    md += ["", "## Wi-Fi profiles (names only)", "", ", ".join(data["network"]["wifi_profiles"]) or "(none found)"]
    write(os.path.join(outdir, "inventory.md"), "\n".join(md) + "\n")
    say(f"Inventory written to {fwd(outdir)} (inventory.md, inventory.json); {len(folders)} folders, "
        f"{len(repos)} repos, {len(vaults)} vaults{', TRUNCATED by time budget' if truncated else ''}")


# ================================================================= move / verify / undo

def _protected_one(p, brain, cloud_inbox=None, allow_git_repo=False):
    low = fwd(p).lower()
    if CLOUD.search(p) and not (cloud_inbox and inside(p, cloud_inbox) and p != os.path.abspath(cloud_inbox)):
        return "inside a cloud-sync folder (only the cloud inbox named in settings.md may be emptied)"
    brain_abs = os.path.abspath(brain)
    brain_real = os.path.realpath(brain)
    for bpath in {fwd(brain_abs).lower(), fwd(brain_real).lower()}:
        if low == bpath or low == bpath + "/_atlas" or low.startswith(bpath + "/_atlas/"):
            return "Atlas core or Git internals"
        if low == bpath + "/_secrets" or low.startswith(bpath + "/_secrets/"):
            return "Atlas secrets folder"
    if "/.git/" in low + "/":
        return "Atlas core or Git internals"
    parts_low = [seg for seg in low.split("/") if seg]
    if any(seg in CRED_NAMES for seg in parts_low):
        return "credential store folder"
    if os.name == "nt":
        win = fwd(os.environ.get("WINDIR", "C:/Windows")).lower()
        bad = [win, "c:/program files", "c:/program files (x86)", "c:/programdata"]
        if any(low == b or low.startswith(b + "/") for b in bad) or "/appdata/" in low + "/":
            return "system, program or application-data folder"
    else:
        for b in ("/system", "/library", "/applications", "/usr", "/etc", "/bin", "/sbin", "/lib", "/opt", "/var",
                  "/boot", "/proc", "/dev"):
            if low == b or low.startswith(b + "/"):
                return "system or program folder"
        uh = fwd(os.path.expanduser("~")).lower()
        for b in ("/library", "/.config", "/.local"):
            if low.startswith(uh + b):
                return "application-data folder"
    if not allow_git_repo:
        brain_lows = {fwd(brain_abs).lower(), fwd(brain_real).lower()}
        parent = os.path.dirname(p)
        while parent and parent != os.path.dirname(parent):
            if os.path.isdir(os.path.join(parent, ".git")) and fwd(parent).lower() not in brain_lows:
                return f"inside Git repository {fwd(parent)} (a repo moves only as a whole)"
            parent = os.path.dirname(parent)
    return None


def _protected(path, brain, cloud_inbox=None, allow_git_repo=False):
    for cand in (os.path.abspath(path), os.path.realpath(path)):
        why = _protected_one(cand, brain, cloud_inbox=cloud_inbox, allow_git_repo=allow_git_repo)
        if why:
            return why
    return None


def _protected_symlink_in_tree(src, brain, cloud_inbox=None, allow_git_repo=False):
    if not os.path.isdir(src) or os.path.islink(src):
        return None
    for dp, dns, fns in os.walk(src, followlinks=False):
        for name in list(dns) + list(fns):
            full = os.path.join(dp, name)
            if os.path.islink(full):
                why = _protected_one(os.path.realpath(full), brain, cloud_inbox=cloud_inbox, allow_git_repo=allow_git_repo)
                if why:
                    return f"symlink {fwd(full)} -> {why}"
    return None


def _same_volume(a, b):
    try:
        return os.stat(a).st_dev == os.stat(os.path.dirname(os.path.abspath(b)) or ".").st_dev
    except OSError:
        return False


def cmd_move(args):
    _root, brain = paths(args)
    plan = load_json(args.plan, {})
    sections = plan.get("sections") or [{"name": "all", "operations": plan.get("operations", [])}]
    if args.section:
        sections = [s for s in sections if s.get("name") == args.section]
        if not sections:
            sys.exit(f"No section named {args.section!r} in the plan.")
    ops, problems = [], []
    seen_dsts = set()
    cloud_inbox = hook_module(brain).settings().get("inbox_cloud", "").strip()
    cloud_inbox = os.path.abspath(os.path.expanduser(cloud_inbox)) if cloud_inbox else None
    for s in sections:
        for op in s.get("operations", []):
            kind = op.get("op", "move")
            src = os.path.abspath(os.path.expanduser(op["src"]))
            dst = os.path.abspath(os.path.expanduser(op["dst"]))
            src_real = os.path.realpath(src)
            dst_real = os.path.realpath(dst)
            dst_key = fwd(dst_real).lower()
            why_src = _protected(src, brain, cloud_inbox, allow_git_repo=(kind == "copy"))
            why_tree = None if why_src else _protected_symlink_in_tree(src, brain, cloud_inbox, allow_git_repo=(kind == "copy"))
            why_dst = _protected(dst, brain, cloud_inbox, allow_git_repo=False)
            if kind not in ("move", "copy"):
                problems.append(f"{src}: unknown op {kind}")
            elif not (os.path.exists(src) or os.path.islink(src)):
                problems.append(f"{src}: does not exist")
            elif os.path.exists(dst) or os.path.islink(dst):
                problems.append(f"{dst}: already exists (Atlas never overwrites)")
            elif dst_key in seen_dsts or any(dst_key.startswith(d + "/") or d.startswith(dst_key + "/") for d in seen_dsts):
                problems.append(f"{dst}: duplicate or overlapping destination in plan")
            elif why_src:
                problems.append(f"{src}: protected source ({why_src})")
            elif why_tree:
                problems.append(f"{src}: protected symlink target ({why_tree})")
            elif why_dst:
                problems.append(f"{dst}: protected destination ({why_dst})")
            elif CLOUD.search(dst) or CLOUD.search(dst_real):
                problems.append(f"{dst}: target inside a cloud-sync folder")
            elif fwd(dst_real).lower().startswith(fwd(src_real).lower() + "/") or fwd(dst).lower().startswith(fwd(src).lower() + "/"):
                problems.append(f"{dst}: target inside its own source")
            else:
                seen_dsts.add(dst_key)
                ops.append((s.get("name", ""), kind, src, dst))
    say(f"move: {len(ops)} operation(s) valid, {len(problems)} problem(s)")
    for p in problems:
        say(f"  PROBLEM {p}")
    for sec, kind, src, dst in ops[:200]:
        say(f"  [{sec}] {kind}: {fwd(src)} -> {fwd(dst)}")
    if problems:
        sys.exit("Fix the plan first; nothing was changed.")
    if not args.execute:
        say("Dry run. Add --execute (and --section NAME for one approved section).")
        return
    rid = run_id(brain, "move-" + (args.section or "all"))
    jdir = os.path.join(brain, "_atlas", "migrations", rid)
    os.makedirs(jdir, exist_ok=True)
    journal = os.path.join(jdir, "journal.jsonl")
    done = 0
    for sec, kind, src, dst in ops:
        if os.path.exists(dst) or os.path.islink(dst):
            sys.exit(f"Refusing overwrite at runtime: {dst} already exists. Journal: {journal}")
        before = manifest(src)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        entry = {"time": now_iso(), "section": sec, "op": kind, "src": fwd(src), "dst": fwd(dst), "files": len(before)}
        if kind == "move" and _same_volume(src, dst):
            os.rename(src, dst)
            entry["method"] = "rename"
        else:
            if os.path.islink(src):
                os.symlink(os.readlink(src), dst)
            elif os.path.isdir(src):
                shutil.copytree(src, dst, symlinks=True, copy_function=shutil.copy2)
            else:
                shutil.copy2(src, dst, follow_symlinks=False)
            entry["method"] = "copy"
        after = manifest(dst)
        if after != before:
            entry["status"] = "VERIFY-FAILED"
            _append(journal, entry)
            sys.exit(f"Checksum mismatch for {dst}. Stopped; source untouched where copied. Journal: {journal}")
        if kind == "move" and entry["method"] == "copy":
            recovery = f"{src}.atlas-recovery-{rid}"
            os.rename(src, recovery)
            entry["recovery"] = fwd(recovery)
        entry["status"] = "ok"
        entry["sha256"] = hashlib.sha256(json.dumps(after, sort_keys=True).encode()).hexdigest()
        _append(journal, entry)
        done += 1
    tool = fwd(os.path.join(brain, "_atlas", "tools", "atlas.py"))
    write(os.path.join(jdir, "README.md"),
          f"# Move run {rid}\n\n{done} operation(s). Undo: `python -I {tool} undo --journal {fwd(journal)} --execute`.\n"
          f"Cross-volume moves left the source as `*.atlas-recovery-{rid}`; delete those only after checking the "
          "targets (`atlas.py verify`).\n")
    say(f"Done: {done} operation(s). Journal: {fwd(journal)}")


def _append(path, entry):
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _journal(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(l) for l in fh if l.strip()]


def cmd_verify(args):
    bad = 0
    for e in _journal(args.journal):
        if e.get("status") != "ok":
            continue
        ok = os.path.exists(e["dst"]) and hashlib.sha256(json.dumps(manifest(e["dst"]), sort_keys=True).encode()) \
            .hexdigest() == e.get("sha256")
        bad += not ok
        say(f"{'OK  ' if ok else 'FAIL'} {e['dst']}")
    sys.exit(1 if bad else 0)


def cmd_undo(args):
    entries = [e for e in _journal(args.journal) if e.get("status") == "ok"]
    undo_id = os.path.basename(os.path.dirname(os.path.abspath(args.journal)))
    steps = []
    for e in reversed(entries):
        if e["op"] == "move" and e.get("method") == "rename":
            steps.append((e["dst"], e["src"]))
        elif e["op"] == "move":
            steps.append((e["recovery"], e["src"]))
            steps.append((e["dst"], f"{e['dst']}.atlas-undone-{undo_id}"))
        else:
            steps.append((e["dst"], f"{e['dst']}.atlas-undone-{undo_id}"))
    for a, b in steps:
        say(f"  {a} -> {b}")
    if not args.execute:
        say("Dry run. Add --execute to undo. Nothing is deleted; copies are renamed to *.atlas-undone-*.")
        return
    for a, b in steps:
        if os.path.exists(b):
            sys.exit(f"Stopped: {b} exists.")
        os.makedirs(os.path.dirname(b), exist_ok=True)
        os.rename(a, b)
    say(f"Undone: {len(steps)} step(s).")




# ================================================================= mark / adopt / code-sync

def cmd_mark(args):
    """Record maintenance or an update check as an empty commit: all devices see it through Git (D29)."""
    _root, brain = paths(args)
    _git(brain, "add", "-A")
    res = _git(brain, "commit", "-q", "--allow-empty", "-m", f"atlas: {args.kind}")
    if args.kind == "update-check":
        set_state(brain, last_update_check=now_iso())
    say(f"marked: atlas: {args.kind}" if res.returncode == 0 else f"commit failed: {res.stderr.strip()}")


def _slug(name):
    return re.sub(r"[^a-z0-9]+", "-", os.path.splitext(name)[0].lower()).strip("-") or "item"


def cmd_adopt(args):
    """Move rules, skills and text that Antigravity's /learn (or anyone) wrote outside Atlas into the brain (D28)."""
    root, brain = paths(args)
    hk = hook_module(brain)
    if args.keep:
        st = get_state(brain)
        st.setdefault("adopt_ignored", []).append(os.path.normcase(os.path.abspath(args.keep)))
        set_state(brain, adopt_ignored=st["adopt_ignored"])
        say(f"kept as is (not reported again): {args.keep}")
        return
    items = hk.foreign_items(root, os.path.expanduser("~") if args.include_global else None)
    if not items:
        say("adopt: nothing outside Atlas")
        return
    plan = []
    for it in items:
        name = _slug(os.path.basename(it["path"]))
        if it["kind"] == "skill":
            plan.append((it, os.path.join(brain, "skills", name), False, "skill -> brain/skills/ (wired into both agents)"))
            continue
        text = read(it["path"])
        if it["kind"] == "rule":
            trig = hk.frontmatter(text).get("trigger", "always_on")
            always = trig == "always_on"
            note = {"always_on": "router line + howto page (stays active in every chat)",
                    "glob": "howto page; if it concerns one repository, move it to that project's 'Never miss'",
                    }.get(trig, "howto page (found by search when needed)")
        else:
            always, note = True, "text outside the Atlas block -> router line + howto page"
        prefix = "learned-gemini-" if it["global"] else "learned-"
        planned_dsts = {os.path.normcase(p_dst) for _i, p_dst, _a, _n in plan}
        cand_dst = os.path.join(brain, "howto", f"{prefix}{name}.md")
        suffix_n = 2
        while os.path.exists(cand_dst) or os.path.normcase(cand_dst) in planned_dsts:
            cand_dst = os.path.join(brain, "howto", f"{prefix}{name}-{suffix_n}.md")
            suffix_n += 1
        plan.append((it, cand_dst, always, note))
    say(f"adopt: {len(plan)} item(s)")
    for it, dst, _always, note in plan:
        say(f"  {it['kind']}: {fwd(it['path'])} -> {fwd(os.path.relpath(dst, root))} ({note})")
    if not args.execute:
        say("Dry run. --execute to adopt (originals are backed up), --keep <path> to leave one item where it is.")
        return
    rid = run_id(brain, "adopt")
    router_lines = []
    for it, dst, always, _note in plan:
        backup(brain, it["path"], rid)
        if it["kind"] == "skill":
            while os.path.exists(dst):
                dst += "-learned"
            shutil.move(it["path"], dst)
            continue
        text = read(it["path"])
        if it["kind"] == "rule":
            end = text.find("\n---", 3) if text.startswith("---") else -1
            body = text[end + 4:].strip() if end > 0 else text.strip()
            os.remove(it["path"])
        else:
            a, b = CORE_MARK
            if a in text and b in text:
                body = (text[: text.index(a)] + text[text.index(b) + len(b):]).strip()
                write(it["path"], text[text.index(a): text.index(b) + len(b)] + "\n")
            else:
                body = text.strip()
                os.remove(it["path"])
        first = re.sub(r"^[#>*\-\s]+", "", next((l for l in body.splitlines() if l.strip()), "learned rule"))[:110]
        src_note = f"{fwd(it['path'])} (adopted {dt.date.today()})"
        page = (f"---\nsummary: {_yaml_quote_scalar(first)}\ntags: [learned]\n"
                f"source: {_yaml_quote_scalar(src_note)}\n---\n"
                f"# {first}\n\n{body}\n")
        write(dst, page)
        if always:
            router_lines.append(f"- {first} (details: `brain/{fwd(os.path.relpath(dst, brain))}`)")
    if router_lines:
        rp = os.path.join(brain, "ROUTER.md")
        write(rp, read(rp).rstrip("\n") + "\n" + "\n".join(router_lines) + "\n")
    _git(brain, "add", "-A")
    _git(brain, "commit", "-q", "-m", f"atlas: adopt {len(plan)} item(s) from outside the brain")
    say(f"Adopted. Backups: _atlas/migrations/{rid}/wiring-backup/. Next: `atlas.py wire --agent <each> --execute` "
        "so adopted skills reach both agents; add `learned` to tags.md if it is missing.")


def cmd_code_sync(args):
    """Second device: clone the repositories that project pages list (`path:` + `remote:`) but that are missing."""
    _root, brain = paths(args)
    hk = hook_module(brain)
    todo = []
    for p in registry(brain):
        fm = hk.frontmatter(read(os.path.join(brain, p["page"])))
        remote = fm.get("remote") if isinstance(fm.get("remote"), str) and "<" not in fm.get("remote") else ""
        for full in p["resolved"]:
            if not os.path.exists(full):
                todo.append((p["slug"], full, remote))
    if not todo:
        say("code-sync: every project folder exists")
        return
    for slug, full, remote in todo:
        say(f"  {slug}: {fwd(full)} " + (f"<- {remote}" if remote else "(no `remote:` on the page, cannot clone)"))
    if not args.execute:
        say("Dry run. Add --execute to clone.")
        return
    for slug, full, remote in todo:
        if remote:
            os.makedirs(os.path.dirname(full), exist_ok=True)
            res = subprocess.run(["git", "clone", "--", remote, full], capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", timeout=600)
            say(f"  {slug}: {'cloned' if res.returncode == 0 else 'FAILED ' + res.stderr.strip()[:200]}")


# ================================================================= state

def cmd_state(args):
    _root, brain = paths(args)
    if args.set:
        kv = {}
        for item in args.set:
            k, _, v = item.partition("=")
            kv[k] = now_iso() if v == "now" else v
        set_state(brain, **kv)
    say(json.dumps(get_state(brain), indent=2, ensure_ascii=False))


BUILTIN_COMMANDS = {
    "init", "wire", "unwire", "routes", "projects", "index", "find", "where", "graph", "context",
    "link", "conflicts", "consolidate", "mcp-serve", "inbox", "mark", "adopt", "code-sync", "probe",
    "trace", "pulse", "check", "deadlines", "calendar", "cal", "todo", "coach", "inventory", "move",
    "verify", "undo", "core-diff", "core-apply", "core-accept", "dev-check", "dev-setup", "state",
    "mail", "ext", "run",
}


def _discover_user_commands(brain):
    """Discover update-safe user CLI commands in `brain/howto/scripts/` and `brain/skills/*/scripts/`.

    Returns `{cmd_name: {"path": abs_path, "rel": brain_rel, "runner": "python"|"sh"|"pwsh"}}`.
    Built-in core commands can never be shadowed.
    """
    cmds = {}
    search_dirs = []
    howto_scripts = os.path.join(brain, "howto", "scripts")
    if os.path.isdir(howto_scripts):
        search_dirs.append(howto_scripts)
    skills_root = os.path.join(brain, "skills")
    if os.path.isdir(skills_root):
        for sk in sorted(os.listdir(skills_root)):
            sk_scripts = os.path.join(skills_root, sk, "scripts")
            if os.path.isdir(sk_scripts):
                search_dirs.append(sk_scripts)

    for sdir in search_dirs:
        for fn in sorted(os.listdir(sdir)):
            if fn.startswith((".", "_")):
                continue
            full = os.path.join(sdir, fn)
            if not os.path.isfile(full):
                continue
            stem, ext = os.path.splitext(fn)
            ext_low = ext.lower()
            if ext_low not in (".py", ".sh", ".ps1"):
                continue
            runner = "python" if ext_low == ".py" else ("sh" if ext_low == ".sh" else "pwsh")
            slug = re.sub(r"[^a-z0-9-]+", "-", stem.lower().replace("_", "-")).strip("-")
            if not slug or slug in BUILTIN_COMMANDS:
                continue
            rel = fwd(os.path.relpath(full, brain))
            cmds.setdefault(slug, {"path": full, "rel": rel, "runner": runner})
            if stem.lower() != slug and stem.lower() not in BUILTIN_COMMANDS:
                cmds.setdefault(stem.lower(), {"path": full, "rel": rel, "runner": runner})
    return cmds


def _exec_user_command(root, brain, cmd_info, extra_argv):
    env = dict(
        os.environ,
        ATLAS_ROOT=root,
        ATLAS_BRAIN=brain,
        ATLAS_SECRETS=os.path.join(brain, "_secrets"),
        ATLAS_CORE_TOOLS=TOOLS_DIR,
    )
    runner = cmd_info["runner"]
    script = cmd_info["path"]
    if runner == "python":
        inv = [sys.executable, "-I", "-B", script] + list(extra_argv)
    elif runner == "sh":
        inv = ["bash", script] + list(extra_argv)
    else:
        pwsh = "powershell" if os.name == "nt" else "pwsh"
        inv = [pwsh, "-NoProfile", "-File", script] + list(extra_argv)
    res = subprocess.run(inv, env=env)
    sys.exit(res.returncode)


def cmd_ext(args):
    """Inspect update-safe user individualizations in the grown layer (`skills/`, `howto/scripts/`, `_secrets/`)."""
    root, brain = paths(args)
    hk = hook_module(brain)
    core_skills_dir = os.path.join(brain, "_atlas", "skills")
    core_names = set(os.listdir(core_skills_dir)) if os.path.isdir(core_skills_dir) else set()
    user_skills_dir = os.path.join(brain, "skills")
    custom_skills, overlays = [], []
    if os.path.isdir(user_skills_dir):
        for name in sorted(os.listdir(user_skills_dir)):
            sk_md = os.path.join(user_skills_dir, name, "SKILL.md")
            if not os.path.isfile(sk_md):
                continue
            fm = hk.frontmatter(read(sk_md))
            trigs = list(hk._as_list(fm.get("triggers"))) + list(hk._as_list(fm.get("aliases")))
            info = {"name": name, "rel": f"skills/{name}/SKILL.md", "triggers": trigs}
            if name in core_names:
                overlays.append(info)
            else:
                custom_skills.append(info)

    raw_cmds = _discover_user_commands(brain)
    seen_paths = {}
    for cname, cinfo in sorted(raw_cmds.items()):
        seen_paths.setdefault(cinfo["rel"], []).append(cname)

    sec_dir = os.path.join(brain, "_secrets")
    secrets_files = sorted(
        f for f in os.listdir(sec_dir) if not f.startswith(".") and os.path.isfile(os.path.join(sec_dir, f))
    ) if os.path.isdir(sec_dir) else []

    if getattr(args, "json", False):
        say(json.dumps({
            "root": fwd(root),
            "custom_commands": [{"aliases": aliases, "rel": rel} for rel, aliases in sorted(seen_paths.items())],
            "custom_skills": custom_skills,
            "core_skill_overlays": overlays,
            "secret_files": [f"_secrets/{f}" for f in secrets_files],
        }, indent=2, ensure_ascii=False))
        return

    say("=== UPDATE-SAFE USER INDIVIDUALIZATION (`brain/` grown layer — never overwritten by `/atlas-update`) ===")
    say(f"Custom CLI commands ({len(seen_paths)} — invoke via `atlas.py <cmd> ...` or `atlas.py run <cmd> ...`):")
    if seen_paths:
        for rel, aliases in sorted(seen_paths.items()):
            say(f"  - {', '.join(aliases)}  ->  brain/{rel}")
    else:
        say("  (none yet — drop `brain/howto/scripts/<name>.py` or `brain/skills/<name>/scripts/<name>.py`)")
    say(f"Custom user skills ({len(custom_skills)} in `brain/skills/` — wired to Claude & Antigravity):")
    for sk in custom_skills:
        tr = f" [triggers: {', '.join(sk['triggers'])}]" if sk["triggers"] else ""
        say(f"  - {sk['name']}  (brain/{sk['rel']}){tr}")
    if not custom_skills:
        say("  (none yet)")
    say(f"Core skill overlays ({len(overlays)} — user account/rule extensions appended on `wire`):")
    for ov in overlays:
        say(f"  - {ov['name']}  (brain/{ov['rel']})")
    if not overlays:
        say("  (none)")
    say(f"Secret config files ({len(secrets_files)} in `brain/_secrets/`, git-ignored & never read by hooks):")
    for sf in secrets_files:
        say(f"  - brain/_secrets/{sf}")
    if not secrets_files:
        say("  (none)")


def cmd_run(args, extra_argv=None):
    """Execute a custom user command from `brain/howto/scripts/` or `brain/skills/*/scripts/`."""
    root, brain = paths(args)
    cmds = _discover_user_commands(brain)
    target = (getattr(args, "target_cmd", None) or "").strip().lower()
    rest = list(extra_argv if extra_argv is not None else (getattr(args, "cmd_args", None) or []))
    if not target or target not in cmds:
        avail = ", ".join(sorted(cmds)) or "(none)"
        sys.exit(f"Unknown user command '{target}'. Available custom commands: {avail}")
    _exec_user_command(root, brain, cmds[target], rest)


def cmd_mail(args, extra_argv=None):
    """Delegate `atlas.py mail ...` to `atlas_mail.py` in the core tools directory."""
    ns = argparse.Namespace(root=args) if (args is None or isinstance(args, str)) else args
    root, _brain = paths(ns)
    mail_script = os.path.join(TOOLS_DIR, "atlas_mail.py")
    if not os.path.isfile(mail_script):
        sys.exit(f"Missing mail engine: {mail_script}")
    mail_args = list(extra_argv or [])
    if "--root" not in mail_args and "-h" not in mail_args and "--help" not in mail_args:
        mail_args = ["--root", root] + mail_args
    res = subprocess.run([sys.executable, "-I", "-B", mail_script] + mail_args)
    sys.exit(res.returncode)


# ================================================================= cold-path hook helpers
# Moved out of `atlas_hook.py` so `python -I atlas_hook.py` parses <85 KB and keeps
# both `invocationNum=1` and `pre_tool_use` strictly <25 ms while staying 100% API-compatible.

HOOK_READONLY_AG_TOOLS = {
    "read_file", "view_file", "view_file_outline", "view_code_item", "grep_search", "find_by_name",
    "list_dir", "list_resources", "read_resource", "read_url", "read_url_content", "search_web",
    "ask_question", "list_plugin_accounts", "search_marketplace", "manage_task", "manage_subagents",
    "update_focus", "update_steps", "read_board", "swarm_wait",
}
_HOOK_BENIGN_REDIRECT_RX = re.compile(
    r"(?i)(?:\b\d+>&\d+|\b[12]>\s*(?:/dev/null|\$null|NUL)\b)"
)
_HOOK_MUTATING_SHELL_RX = re.compile(
    r"(?i)(?:(?<!-)--(?:execute|fix)\b|\btodo\s+(?:done|move|unschedule|skip|reopen|add)\b|"
    r"\bcal\s+(?:create|update|delete|rsvp|sync|push|auth|resolve|init)\b|"
    r"\bcoach\s+(?:note|sync|zwo|push|set-profile|add-rule|auth-[a-z-]+)\b|"
    r"\bconflicts\s+(?:add|resolve)\b|\bmark\s+(?:maintenance|update-check)\b|\bstate\s+--set\b|"
    r"\binbox\s+(?:pull|clear)\b|"
    r"\bmail\s+(?:init|ingest|move|copy|trash|delete|flags|labels|mkdir)\b|"
    r"\bgit(?:\.exe)?\s+(?:-[Cc]\s+(?:\"[^\"]+\"|'[^']+'|\S+)\s+)*(?:commit|push|add|tag|checkout|switch|merge|rebase|reset|stash|clean|rm|mv|"
    r"branch\s+-[dDmM]|remote\s+(?:add|remove|rm|set-url|rename))\b|"
    r"\bfind\b[^\n]*\s-(?:delete|exec|execdir|ok|okdir)\b|"
    r"\b(?:rm|mv|cp|mkdir|rmdir|touch|chmod|chown|ln|tee|install|dd|truncate|"
    r"del|erase|ren|copy|move|icacls|attrib|"
    r"Set-Content|Add-Content|Out-File|Remove-Item|Move-Item|Copy-Item|New-Item|Rename-Item|Clear-Content)\b|"
    r"\bsed\s+(?:-[A-Za-z]*i|--in-place)\b|\bperl\s+-[A-Za-z]*i|"
    r"\b(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?\s+(?:-[A-Za-z0-9.]+\s+)*-[A-Za-z]*c(?:[\s\"']|$))"
)
_HOOK_READONLY_CMD_HEAD_RX = re.compile(
    r"(?i)^(?:ls|dir|cat|head|tail|more|grep|egrep|fgrep|rg|find|findstr|wc|stat|file|pwd|whoami|id|uname|date|echo|ps|"
    r"which|where(?:\.exe)?|type|true|diff|sort|uniq|cut|tr|"
    r"Get-ChildItem|Get-Content|Get-Item|Get-ItemProperty|Get-Location|Select-String|Test-Path|"
    r"Where-Object|Select-Object|Measure-Object|Sort-Object|Format-Table|Format-List|Out-String|Write-Output|"
    r"git(?:\.exe)?\s+(?:-C\s+(?:\"[^\"]+\"|'[^']+'|\S+)\s+)?(?:status|log|diff|show|branch|rev-parse|rev-list|ls-files|check-ignore|ls-remote|remote)|"
    r"(?:[\"']?(?:[A-Za-z]:[\\/][^\"']+?|/[^\"'\s]+?)[\\/])?(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?[\"']?"
    r"(?:\s+-\d+(?:\.\d+)?)?(?:\s+-[IBu]+)*\s+(?:[\"'][^\"']*atlas(?:_mail)?\.py[\"']|\S*atlas(?:_mail)?\.py))(?=$|\s)"
)


def hook_parse_error_groups(err_log, age_fn, max_age_days=1.0, newer_than=""):
    if not err_log or not os.path.isfile(err_log):
        return []
    try:
        with open(err_log, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return []
    groups = {}
    for line in lines:
        m = re.match(r"^\[([^\]]+)\]\s+(.+)$", line)
        if not m:
            continue
        iso, rest = m.group(1).strip(), m.group(2).strip()
        age = age_fn(iso)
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
                "where": where, "exc_type": exc_type, "msg": msg,
                "count": 1, "latest_iso": iso, "is_timeout": is_timeout,
            }
        else:
            g["count"] += 1
            if iso > g["latest_iso"]:
                g["latest_iso"] = iso
                if msg:
                    g["msg"] = msg
            g["is_timeout"] = g["is_timeout"] and is_timeout
    return sorted(groups.values(), key=lambda g: (1 if g["is_timeout"] else 0, -g["count"], g["where"], g["exc_type"]))


def hook_foreign_items(brain, st, root, user_home=None):
    out = []
    skills = set()
    for base in (os.path.join(brain, "_atlas", "skills"), os.path.join(brain, "skills")):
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
    ignored = set((st or {}).get("adopt_ignored", []))
    snapshot = set((st or {}).get("gemini_snapshot", []))
    return [i for i in out if os.path.normcase(i["path"]) not in ignored
            and not (i["global"] and os.path.normcase(i["path"]) in snapshot)]


def hook_split_shell_segments(cmd):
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


def hook_is_readonly_shell_cmd(cmd_raw):
    cmd = _HOOK_BENIGN_REDIRECT_RX.sub(" ", str(cmd_raw or "")).strip()
    if not cmd:
        return True
    if _HOOK_MUTATING_SHELL_RX.search(cmd):
        return False
    parts = hook_split_shell_segments(cmd)
    if parts is None:
        return False
    if not parts:
        return True
    for seg in parts:
        seg_clean = seg.strip()
        if seg_clean and not _HOOK_READONLY_CMD_HEAD_RX.match(seg_clean):
            return False
    return True


def hook_parse_antigravity_turn(transcript_path, ag_work_rx, ignored_tools_rx):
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
        return "", bool(ag_work_rx.search(tail[-60_000:]))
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
            tlow = str(tc.get("name") or "").strip().lower()
            if not tlow or ignored_tools_rx.search(tlow) or tlow in HOOK_READONLY_AG_TOOLS:
                continue
            if tlow in ("run_command", "run_shell_command", "bash"):
                args_obj = tc.get("args")
                if isinstance(args_obj, str):
                    try:
                        args_obj = json.loads(args_obj)
                    except ValueError:
                        args_obj = {}
                if not isinstance(args_obj, dict):
                    args_obj = {}
                raw_cmd = args_obj.get("CommandLine") or args_obj.get("command") or ""
                if isinstance(raw_cmd, str) and raw_cmd.startswith('"') and raw_cmd.endswith('"'):
                    try:
                        raw_cmd = json.loads(raw_cmd)
                    except ValueError:
                        pass
                if raw_cmd and hook_is_readonly_shell_cmd(raw_cmd):
                    continue
            did_work = True
    return "\n\n".join(contents), did_work


def hook_detect_deleted_open_calendar_tasks(brain, git_fn, fm_fn, cal_tokens_fn, ce, cs):
    if not os.path.isdir(os.path.join(brain, ".git")):
        return []
    st_res = git_fn("status", "--porcelain", "--", "calendar")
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
    # Collect all live sync IDs and normalized checkbox items across every calendar/*.md layer
    # so moving either a synced (`<!-- g:... -->`) or local task between layers never triggers a false alarm.
    all_live_sync_ids = set()
    all_live_items = []
    cal_dir = os.path.join(brain, "calendar")
    if os.path.isdir(cal_dir):
        for fn in os.listdir(cal_dir):
            if fn.lower().endswith(".md"):
                fp = os.path.join(cal_dir, fn)
                if os.path.isfile(fp):
                    try:
                        with open(fp, encoding="utf-8", errors="replace") as fh:
                            layer_txt = fh.read()
                        is_ro_layer = str(fm_fn(layer_txt).get("cal_mode") or "").strip().lower() == "read-only"
                        for _i, _b, r_ln in ce.find_checkbox_lines(layer_txt.splitlines()):
                            cl_r, c_uid = cs.strip_sync_comment(r_ln)
                            if c_uid:
                                all_live_sync_ids.add(c_uid)
                            if not is_ro_layer:
                                n_it = ce._norm_todo_compare(cl_r)
                                if n_it:
                                    all_live_items.append((n_it, cal_tokens_fn(n_it)))
                    except OSError:
                        pass
    deleted = []
    for rel in dirty_rels:
        head_res = git_fn("show", f"HEAD:{rel}")
        if head_res.returncode != 0 or not head_res.stdout:
            continue
        if str(fm_fn(head_res.stdout).get("cal_mode") or "").strip().lower() == "read-only":
            continue
        head_lines = head_res.stdout.splitlines()
        cal_path = os.path.join(brain, rel)
        if os.path.isfile(cal_path):
            try:
                with open(cal_path, encoding="utf-8", errors="replace") as fh:
                    cur_text = fh.read()
            except OSError:
                continue
            if str(fm_fn(cur_text).get("cal_mode") or "").strip().lower() == "read-only":
                continue
            cur_lines = cur_text.splitlines()
        else:
            cur_lines = []
        cur_all = list(all_live_items)
        cur_sync_ids = set(all_live_sync_ids)
        for _idx, _box, rest in ce.find_checkbox_lines(cur_lines):
            clean_r, cur_uid = cs.strip_sync_comment(rest)
            if cur_uid:
                cur_sync_ids.add(cur_uid)
            n = ce._norm_todo_compare(clean_r)
            if n:
                cur_all.append((n, cal_tokens_fn(n)))
        for _idx, box, rest in ce.find_checkbox_lines(head_lines):
            if box != " " or "[workout" in rest.lower():
                continue
            head_clean, head_uid = cs.strip_sync_comment(rest)
            if head_uid and head_uid in cur_sync_ids:
                continue
            old_norm = ce._norm_todo_compare(head_clean)
            if len(old_norm) < 3:
                continue
            old_toks = cal_tokens_fn(old_norm)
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


