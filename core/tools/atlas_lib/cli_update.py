"""Atlas core update, 3-way merge, rollback, upgrade, and Atlas Dev CLI commands (Python 3 stdlib only)."""
import datetime as dt
import os
import re
import shutil
import subprocess
import sys
import tempfile

from atlas_lib.cli_core import (
    DEFAULT_UPSTREAM, TOOLS_DIR, _copy_plan, _git, dump_json, fwd, get_state, hook_module,
    inside, load_json, now_iso, paths, read, render, run_id, say, set_state, sha256_file, state_path, write,
)

# ================================================================= core-diff / core-apply

BASE = ".base"            # _atlas/.base: the upstream core as last installed (the "base" of a three-way update)
ROUTER_BASE = "__router_core__.md"
CORE_SKIP_DIRS = ("memory", "migrations", "cache", "__pycache__", BASE)


def _core_files(base):
    out = {}
    if not os.path.isdir(base):
        return out
    for dp, dns, fns in os.walk(base):
        dns[:] = [d for d in dns if d not in CORE_SKIP_DIRS]
        for fn in fns:
            if fn.startswith("state.json") or fn.startswith("conflicts.json") or fn == ROUTER_BASE or fn.endswith((".pyc", ".pyo", ".lock", ".tmp")):
                continue
            full = os.path.join(dp, fn)
            out[fwd(os.path.relpath(full, base))] = sha256_file(full)
    return out


def _source_core(src, modules):
    files = {}
    for base in [os.path.join(src, "core")] + [os.path.join(src, "modules", m, "core") for m in modules]:
        if os.path.isdir(base):
            for rel, h in _core_files(base).items():
                files[rel] = (h, os.path.join(base, rel))
    return files


def _vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "0")[:3]) or (0,)


def _router_values(brain, root):
    st = get_state(brain)
    return {"ROOT": fwd(root), "USER_NAME": st.get("user_name") or "the user",
            "LANGUAGE": st.get("language") or "English", "DATE": (st.get("installed") or now_iso())[:10]}


def _router_core(text):
    a, b = "<!-- atlas:core:start -->", "<!-- atlas:core:end -->"
    if a in text and b in text:
        return text[text.index(a): text.index(b) + len(b)]
    return None


def _write_base(brain, src, modules, root):
    """Remember the upstream core (and the rendered router core block) this Atlas now runs on."""
    base = os.path.join(brain, "_atlas", BASE)
    for rel, (_h, path) in _source_core(src, modules).items():
        os.makedirs(os.path.dirname(os.path.join(base, rel)), exist_ok=True)
        shutil.copy2(path, os.path.join(base, rel))
    block = _router_core(render(read(os.path.join(src, "core", "templates", "router.md")), _router_values(brain, root)))
    if block:
        write(os.path.join(base, ROUTER_BASE), block + "\n")


def _three_way(local, base, upstream):
    """Decision for one file (hashes or texts; None = missing)."""
    if local == upstream:
        return "same"
    if upstream is None:
        return "remove" if base is not None and local == base else "keep-local"
    if local is None:
        return "add"
    if base is None or local == base:
        return "update"
    if upstream == base:
        return "keep-local"
    return "conflict"


def _merge_text(local_path, base_path, upstream_path):
    """git merge-file: (merged text, clean?)."""
    res = subprocess.run(["git", "merge-file", "-p", "-L", "yours (this Atlas)", "-L", "base", "-L", "upstream",
                          local_path, base_path, upstream_path], capture_output=True, text=True, encoding="utf-8",
                         errors="replace")
    return res.stdout, res.returncode == 0


def _upgrades(src, v_from, v_to):
    """Declarative upgrade steps from core/upgrades/<version>.json for v_from < version <= v_to."""
    udir = os.path.join(src, "core", "upgrades")
    out = []
    if os.path.isdir(udir):
        for fn in os.listdir(udir):
            if fn.endswith(".json"):
                v = fn[:-5]
                if _vtuple(v_from) < _vtuple(v) <= _vtuple(v_to):
                    out.append((_vtuple(v), v, load_json(os.path.join(udir, fn), {})))
    return [(v, data) for _t, v, data in sorted(out)]


def _ensure_coach_index_link(brain, execute=True):
    idx_file = os.path.join(brain, "INDEX.md")
    if not os.path.isfile(idx_file):
        return False
    idx_text = read(idx_file)
    if "coach/README.md" in idx_text:
        return False
    if execute:
        row = "| `coach/` | Sport-Coach hub: athlete profile, thresholds, macro periodization, 3-epoch power curve, activity log | `coach/README.md` |\n"
        if "| `calendar/` |" in idx_text:
            idx_text = idx_text.replace("| `calendar/` |", row + "| `calendar/` |", 1)
        elif "| `self/` |" in idx_text:
            idx_text = idx_text.replace("| `self/` |", row + "| `self/` |", 1)
        else:
            idx_text = idx_text.rstrip() + "\n- Sport-Coach Hub: `coach/README.md`\n"
        write(idx_file, idx_text)
    return True


def _apply_upgrade(brain, src, values, data, dry):
    """Mechanical, additive and idempotent: never overwrites the user's content. Returns (actions, notes)."""
    acts = []
    for d in data.get("dirs", []):
        if not os.path.isdir(os.path.join(brain, d)):
            acts.append(f"create folder {d}/")
            if not dry:
                os.makedirs(os.path.join(brain, d), exist_ok=True)
    for rel in data.get("skeleton_add", []):
        dst, s = os.path.join(brain, rel), os.path.join(src, "skeleton", rel)
        if not os.path.exists(dst) and os.path.exists(s):
            acts.append(f"add {rel} (from the skeleton)")
            if not dry:
                write(dst, render(read(s), values))
    for m in data.get("modules_add", []):
        st = get_state(brain)
        mods = list(st.get("modules", []))
        if m not in mods:
            acts.append(f"enable module `{m}`")
            if not dry:
                mods.append(m)
                set_state(brain, modules=mods)
        mhome = os.path.join(src, "modules", m, "home")
        if os.path.isdir(mhome):
            for s_path, d_path in _copy_plan(mhome, brain):
                rel_d = fwd(os.path.relpath(d_path, brain))
                if not os.path.exists(d_path):
                    acts.append(f"add {rel_d} (from module {m})")
                    if not dry:
                        os.makedirs(os.path.dirname(d_path), exist_ok=True)
                        if d_path.endswith((".md", ".gitignore", ".ignore")):
                            write(d_path, render(read(s_path), values))
                        else:
                            shutil.copy2(s_path, d_path)
        if m == "coach":
            if _ensure_coach_index_link(brain, execute=not dry):
                acts.append("INDEX.md: link `coach/README.md`")
    readme_coach = os.path.join(brain, "coach", "README.md")
    rdy_coach = os.path.join(brain, "coach", "readiness.md")
    pb_coach = os.path.join(brain, "coach", "playbook.md")
    if os.path.isfile(readme_coach):
        rc_txt = read(readme_coach)
        need_link = (
            ("readiness.md" not in rc_txt and (os.path.isfile(rdy_coach) or "coach/readiness.md" in data.get("skeleton_add", [])))
            or ("playbook.md" not in rc_txt and (os.path.isfile(pb_coach) or "coach/playbook.md" in data.get("skeleton_add", [])))
        )
        if need_link:
            acts.append("coach/README.md: link `readiness.md` / `playbook.md`")
            if not dry:
                from atlas_lib import cli_coach as _cco; _cco._ensure_coach_readiness_link(brain, execute=True)
    sp = os.path.join(brain, "settings.md")
    for key, val in (data.get("settings_add") or {}).items():
        if os.path.exists(sp):
            text = read(sp)
            from atlas_lib import frontmatter as _fm_u
            end = _fm_u._find_frontmatter_close(text)
            if end > 0 and not re.search(rf"(?m)^{re.escape(key)}\s*:", text[:end]):
                acts.append(f"settings.md: add `{key}: {val.split('#')[0].strip()}` (default)")
                if not dry:
                    write(sp, text[:end] + f"\n{key}: {val}" + text[end:])
    tp = os.path.join(brain, "tags.md")
    for row in data.get("tags_add", []):
        if os.path.exists(tp) and f"**{row[0]}**" not in read(tp):
            acts.append(f"tags.md: add tag `{row[0]}`")
            if not dry:
                write(tp, read(tp).rstrip("\n") + f"\n| **{row[0]}** | {row[1]} | {row[2] if len(row) > 2 else ''} |\n")
    return acts, list(data.get("notes", []))


HARD_CORE_PREFIXES = (
    "tools/", "hooks/", "skills/", "agents/", "upgrades/", "VERSION",
)


def _plan_core(brain, root, src, hard=False):
    st = get_state(brain)
    modules = list(st.get("modules", []))
    atlas_dir = os.path.join(brain, "_atlas")
    try:
        v_old = read(os.path.join(atlas_dir, "VERSION")).strip()
        v_new = read(os.path.join(src, "core", "VERSION")).strip()
    except OSError:
        v_old, v_new = "0", "0"
    for _v, udata in _upgrades(src, v_old, v_new):
        for m in udata.get("modules_add", []):
            if m not in modules:
                modules.append(m)
    new = _source_core(src, modules)
    local = _core_files(atlas_dir)
    base = _core_files(os.path.join(atlas_dir, BASE))
    items = []
    for rel in sorted(set(new) | set(local) | set(base)):
        if rel.startswith("upgrades/") and rel not in new:
            continue
        up_h = new.get(rel, (None, None))[0]
        loc_h = local.get(rel)
        if (hard or rel.startswith(HARD_CORE_PREFIXES)) and up_h is not None:
            decision = "same" if loc_h == up_h else ("add" if loc_h is None else "update")
        else:
            decision = _three_way(loc_h, base.get(rel), up_h)
        items.append((rel, decision))
    # The router's core block (in brain/ROUTER.md) is always updated to upstream; personal rules after <!-- atlas:core:end --> stay untouched.
    router_path = os.path.join(brain, "ROUTER.md")
    local_block = _router_core(read(router_path)) if os.path.exists(router_path) else None
    up_block = _router_core(render(read(os.path.join(src, "core", "templates", "router.md")),
                                   _router_values(brain, root)))
    bp = os.path.join(atlas_dir, BASE, ROUTER_BASE)
    if os.path.exists(bp):
        base_block = read(bp).strip()
    else:  # Atlas installed before 0.4: the installed template is the base
        tpl = os.path.join(atlas_dir, "templates", "router.md")
        base_block = _router_core(render(read(tpl), _router_values(brain, root))) if os.path.exists(tpl) else None
    if local_block is None:
        router = "missing"
    elif local_block == up_block or up_block is None:
        router = "same"
    else:
        router = "update"
    return {"items": items, "new": new, "router": (router, local_block, base_block, up_block), "v_old": v_old,
            "v_new": v_new, "modules": modules}


def _changelog(src, v_old, v_new):
    p = os.path.join(src, "CHANGELOG.md")
    if not os.path.exists(p):
        return []
    out, take = [], False
    for line in read(p).splitlines():
        m = re.match(r"^##\s*\[?v?(\d+\.\d+\.\d+)", line)
        if m:
            take = _vtuple(v_old) < _vtuple(m.group(1)) <= _vtuple(v_new)
        if take:
            out.append(line)
    return out


def _resolve_source(brain, src_arg):
    """Resolve a local life-atlas path or clone upstream into a temporary folder."""
    if src_arg and os.path.isdir(src_arg):
        return os.path.abspath(src_arg), None
    st = get_state(brain)
    url = src_arg or st.get("upstream") or DEFAULT_UPSTREAM
    if os.path.isdir(url):
        return os.path.abspath(url), None
    tmp = tempfile.mkdtemp(prefix="atlas-up-")
    res = subprocess.run(["git", "clone", "--depth", "1", "--", url, tmp], capture_output=True, text=True)
    if res.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        sys.exit(f"Could not clone upstream {url}: {(res.stderr or res.stdout).strip()}")
    return tmp, tmp


def _needs_legacy_coach_profile_cleanup(brain):
    """Return True if brain/coach/profile.md still holds an untouched pre-v1.8.2 legacy template."""
    prof_p = os.path.join(brain, "coach", "profile.md")
    if not os.path.isfile(prof_p):
        return False
    try:
        from atlas_lib import coach_engine as _ce
        return _ce.is_legacy_untouched_skeleton_profile(read(prof_p))
    except Exception:
        return False


def cmd_core_diff(args, apply=False):
    root, brain = paths(args)
    src, cleanup = _resolve_source(brain, getattr(args, "source", None))
    try:
        if apply and args.execute and not getattr(args, "bootstrapped", False):
            src_tool = os.path.join(src, "core", "tools", "atlas.py")
            cur_tool = os.path.join(TOOLS_DIR, "atlas.py")
            src_upd = os.path.join(src, "core", "tools", "atlas_lib", "cli_update.py")
            cur_upd = os.path.abspath(__file__)
            need_boot = (
                (os.path.isfile(src_tool) and os.path.isfile(cur_tool) and sha256_file(src_tool) != sha256_file(cur_tool))
                or (os.path.isfile(src_upd) and sha256_file(src_upd) != sha256_file(cur_upd))
            )
            if os.path.isfile(src_tool) and need_boot:
                try:
                    compile(read(src_tool), src_tool, "exec")
                    src_ok = True
                except Exception:
                    src_ok = False
                if src_ok:
                    cmd = [sys.executable, "-I", "-B", src_tool, "--root", root, "core-apply", "--source", src,
                           "--execute", "--bootstrapped"]
                    if getattr(args, "user_home", None):
                        cmd += ["--user-home", args.user_home]
                    if getattr(args, "hard", False):
                        cmd.append("--hard")
                    res = subprocess.run(cmd)
                    sys.exit(res.returncode)
        plan = _plan_core(brain, root, src, hard=getattr(args, "hard", False))
        groups = {}
        for rel, what in plan["items"]:
            groups.setdefault(what, []).append(rel)
        router = plan["router"][0]
        ups = _upgrades(src, plan["v_old"], plan["v_new"])
        values = _router_values(brain, root)
        say(f"update: installed {plan['v_old']} -> source {plan['v_new']}")
        is_hard = bool(getattr(args, "hard", False))
        local_core = _core_files(os.path.join(brain, "_atlas"))
        base_core = _core_files(os.path.join(brain, "_atlas", BASE))
        labels = {"update": "update (forced --hard)" if is_hard else "update (upstream changed, yours untouched)",
                  "add": "new from upstream",
                  "remove": "dropped upstream", "keep-local": "kept: changed only in this Atlas",
                  "conflict": "CONFLICT: changed here and upstream -> three-way merge"}
        for what in ("update", "add", "remove", "keep-local", "conflict"):
            for rel in groups.get(what, []):
                lbl = labels[what]
                if what == "update" and not is_hard and rel.startswith(HARD_CORE_PREFIXES):
                    if base_core.get(rel) and local_core.get(rel) and local_core.get(rel) != base_core.get(rel):
                        lbl = "update (managed core overwrite)"
                say(f"  {lbl}: _atlas/{rel}")
        if router not in ("same", "missing"):
            say(f"  router core block: {labels.get(router, router)} (your personal part always stays)")
        notes = []
        for v, data in ups:
            acts, n = _apply_upgrade(brain, src, values, data, dry=True)
            for a in acts:
                say(f"  upgrade {v}: {a}")
            notes += [f"{v}: {x}" for x in n]
        for x in notes:
            say(f"  agent task {x}")
        legacy_prof_cleanup = _needs_legacy_coach_profile_cleanup(brain)
        if legacy_prof_cleanup:
            say("  upgrade cleanup: coach/profile.md (neutralize untouched pre-v1.8.2 legacy template placeholders)")
        log = _changelog(src, plan["v_old"], plan["v_new"])
        if log:
            say("changelog:\n  " + "\n  ".join(log[:40]))
        pending = (
            [w for _r, w in plan["items"] if w not in ("same",)]
            or router not in ("same", "missing")
            or ups
            or legacy_prof_cleanup
        )
        if not pending:
            if apply and args.execute:
                _git(brain, "commit", "-q", "--allow-empty", "-m", "atlas: update-check")
            say("up to date: nothing to apply")
            return
        if not apply:
            return
        if not args.execute:
            say("Dry run. Add --execute: backs up, applies, re-wires, probes, and rolls back by itself if a probe fails.")
            return
        _core_apply(args, root, brain, src, plan, ups, values)
    finally:
        if cleanup:
            shutil.rmtree(cleanup, ignore_errors=True)


def _core_apply(args, root, brain, src, plan, ups, values):
    atlas_dir = os.path.join(brain, "_atlas")
    rid = run_id(brain, "core")
    rdir = os.path.join(atlas_dir, "migrations", rid)
    bdir = os.path.join(rdir, "core-backup")
    for sub in ("", BASE):  # back up the whole current core and its base
        srcdir = os.path.join(atlas_dir, sub)
        for rel in _core_files(srcdir) if sub == "" else list(_core_files(srcdir)) + [ROUTER_BASE]:
            p = os.path.join(srcdir, rel)
            if os.path.exists(p):
                os.makedirs(os.path.dirname(os.path.join(bdir, sub, rel)), exist_ok=True)
                shutil.copy2(p, os.path.join(bdir, sub, rel))
    for rel in ("ROUTER.md", "INDEX.md", "settings.md", "tags.md"):
        if os.path.exists(os.path.join(brain, rel)):
            os.makedirs(os.path.join(rdir, "grown-backup"), exist_ok=True)
            shutil.copy2(os.path.join(brain, rel), os.path.join(rdir, "grown-backup", rel))
    if _needs_legacy_coach_profile_cleanup(brain):
        prof_src = os.path.join(brain, "coach", "profile.md")
        prof_bak = os.path.join(rdir, "grown-backup", "coach", "profile.md")
        os.makedirs(os.path.dirname(prof_bak), exist_ok=True)
        shutil.copy2(prof_src, prof_bak)
    if os.path.isfile(state_path(brain)):
        os.makedirs(rdir, exist_ok=True)
        shutil.copy2(state_path(brain), os.path.join(rdir, "state-backup.json"))
    result = {"updated": [], "added": [], "removed": [], "kept": [], "merged": [], "conflicts": []}
    for rel, what in plan["items"]:
        cur = os.path.join(atlas_dir, rel)
        up = plan["new"].get(rel, (None, None))[1]
        if what in ("update", "add"):
            os.makedirs(os.path.dirname(cur), exist_ok=True)
            shutil.copy2(up, cur)
            result["updated" if what == "update" else "added"].append(rel)
        elif what == "remove":
            os.remove(cur)
            result["removed"].append(rel)
        elif what == "keep-local":
            result["kept"].append(rel)
        elif what == "conflict":
            basef = os.path.join(atlas_dir, BASE, rel)
            merged, clean = _merge_text(cur, basef, up) if os.path.exists(basef) else ("", False)
            if clean:
                write(cur, merged)
                result["merged"].append(rel)
            else:
                cdir = os.path.join(rdir, "conflicts")
                os.makedirs(os.path.dirname(os.path.join(cdir, rel)), exist_ok=True)
                if merged:
                    write(os.path.join(cdir, rel), merged)
                shutil.copy2(up, os.path.join(cdir, rel + ".upstream"))
                result["conflicts"].append(rel)
    router, local_block, base_block, up_block = plan["router"]
    rp = os.path.join(brain, "ROUTER.md")
    if router in ("update", "conflict") and up_block:
        new_block = up_block
        if router == "conflict" and base_block:
            tmp = os.path.join(rdir, "router")
            os.makedirs(tmp, exist_ok=True)
            for name, text in (("local", local_block), ("base", base_block), ("up", up_block)):
                write(os.path.join(tmp, name), text + "\n")
            merged, clean = _merge_text(*(os.path.join(tmp, n) for n in ("local", "base", "up")))
            new_block = merged.strip() if clean else None
            (result["merged"] if clean else result["conflicts"]).append("ROUTER.md core block")
        else:
            result["updated"].append("ROUTER.md core block")
        if new_block:
            text = read(rp)
            write(rp, text.replace(local_block, new_block, 1))
    notes = []
    for v, data in ups:
        acts, n = _apply_upgrade(brain, src, values, data, dry=False)
        result.setdefault("upgrades", []).extend(f"{v}: {a}" for a in acts)
        notes += [f"{v}: {x}" for x in n]
    try:
        prof_p = os.path.join(brain, "coach", "profile.md")
        if _needs_legacy_coach_profile_cleanup(brain):
            from atlas_lib import coach_engine as _ce
            skel_p = os.path.join(src, "skeleton", "coach", "profile.md")
            clean_tpl = render(read(skel_p), values) if os.path.isfile(skel_p) else None
            new_prof, prof_changed = _ce.neutralize_legacy_skeleton_profile(read(prof_p), clean_template=clean_tpl)
            if prof_changed:
                write(prof_p, new_prof)
                result.setdefault("upgrades", []).append(
                    "coach/profile.md: neutralized untouched pre-v1.8.2 template placeholders"
                )
        hk_new = hook_module(brain)
        from atlas_lib import cli_coach as _cco
        if "coach" in plan.get("modules", []) or os.path.isdir(os.path.join(brain, "coach")):
            _cco._coach_init(root, brain, hk_new, execute=True, quiet=True, preserve_existing_profile=True)
        act_json_p = os.path.join(brain, "coach", "activities.json")
        if os.path.isfile(act_json_p):
            raw_acts = load_json(act_json_p, [])
            acts_list = raw_acts.get("activities", []) if isinstance(raw_acts, dict) else (raw_acts if isinstance(raw_acts, list) else [])
            if acts_list:
                ftp_w_u, w_kg_u = _cco._extract_profile_numbers(brain, hk_new)
                _cco._rebuild_coach_markdown_files(brain, acts_list, ftp_watts=ftp_w_u, weight_kg=w_kg_u)
        # Clean up legacy pre-v1.7.0 HTML dashboard cache files on upgrade
        for legacy_cache in ("calendar.html", "cal_csrf.txt", "_cal_server.py"):
            lp = os.path.join(atlas_dir, "cache", legacy_cache)
            if os.path.isfile(lp):
                try:
                    os.remove(lp)
                except OSError:
                    pass
    except Exception as exc:
        say(f"WARN post-upgrade sync/cleanup: {type(exc).__name__}: {exc}")
    # The new base is the upstream we just considered; unresolved conflicts keep their old base until accepted.
    unresolved = set(result["conflicts"])
    base_dir = os.path.join(atlas_dir, BASE)
    for rel, (_h, path) in plan["new"].items():
        if rel not in unresolved:
            os.makedirs(os.path.dirname(os.path.join(base_dir, rel)), exist_ok=True)
            shutil.copy2(path, os.path.join(base_dir, rel))
    for rel in result["removed"]:
        if os.path.exists(os.path.join(base_dir, rel)):
            os.remove(os.path.join(base_dir, rel))
    if up_block and "ROUTER.md core block" not in unresolved:
        write(os.path.join(base_dir, ROUTER_BASE), up_block + "\n")
    set_state(brain, version=plan["v_new"], last_update_check=now_iso())
    dump_json(os.path.join(rdir, "applied.json"), {"source": fwd(src), "from": plan["v_old"], "to": plan["v_new"],
                                                   "result": result, "notes": notes})
    # Re-wire with the NEW tool and probe every wired agent; any failure rolls everything back.
    tool = os.path.join(atlas_dir, "tools", "atlas.py")
    st = get_state(brain)
    wired = dict(st.get("wired", {})) if isinstance(st.get("wired"), dict) else {}
    # Auto-detect project-scoped agent wiring in root if state.json lost it
    if "antigravity:project" not in wired and (
        os.path.isfile(os.path.join(root, "GEMINI.md"))
        or os.path.isfile(os.path.join(root, ".agents", "hooks.json"))
        or os.path.isdir(os.path.join(root, ".agents", "skills"))
    ):
        g_md = read(os.path.join(root, "GEMINI.md")) if os.path.isfile(os.path.join(root, "GEMINI.md")) else ""
        wired["antigravity:project"] = {
            "hooks": fwd(os.path.join(root, ".agents", "hooks.json")),
            "python": fwd(sys.executable),
            "router_mode": "copy" if "atlas:router:start" in g_md else "include",
        }
    if "claude:project" not in wired and (
        os.path.isfile(os.path.join(root, "CLAUDE.md"))
        or os.path.isfile(os.path.join(root, ".claude", "settings.json"))
        or os.path.isdir(os.path.join(root, ".claude", "skills"))
    ):
        wired["claude:project"] = {
            "hooks": fwd(os.path.join(root, ".claude", "settings.json")),
            "python": fwd(sys.executable),
            "router_mode": "include",
        }
    failed = []
    wired_meta = {}
    for key, info in wired.items():
        agent, scope = key.split(":")
        rmode = (info or {}).get("router_mode") or "include"
        if agent == "antigravity" and scope == "project" and os.path.isfile(os.path.join(root, "GEMINI.md")):
            if "atlas:router:start" in read(os.path.join(root, "GEMINI.md")):
                rmode = "copy"
        grant_flag = bool((info or {}).get("grant"))
        wired_meta[key] = (rmode, grant_flag)
        base_cmd = [sys.executable, "-I", "-B", tool, "--root", root]
        wire_cmd = base_cmd + ["wire", "--agent", agent, "--scope", scope, "--router-mode", rmode, "--execute"]
        if grant_flag:
            wire_cmd.append("--grant")
        if getattr(args, "user_home", None):
            wire_cmd += ["--user-home", args.user_home]
        r1 = subprocess.run(wire_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        r2 = subprocess.run(base_cmd + ["probe", "--agent", agent, "--scope", scope] +
                            (["--user-home", args.user_home] if getattr(args, "user_home", None) else []),
                            capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r1.returncode or r2.returncode:
            failed.append(f"{key}: {(r1.stdout + r1.stderr + r2.stdout + r2.stderr).strip()[-400:]}")
    if failed:
        _restore(brain, rdir)
        rollback_warns = []
        for key in wired:
            agent, scope = key.split(":")
            rmode, grant_flag = wired_meta.get(key, ("include", False))
            rb_cmd = [sys.executable, "-I", "-B", tool, "--root", root, "wire", "--agent", agent, "--scope", scope,
                      "--router-mode", rmode, "--execute"]
            if grant_flag:
                rb_cmd.append("--grant")
            if getattr(args, "user_home", None):
                rb_cmd += ["--user-home", args.user_home]
            rb_res = subprocess.run(rb_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
            if rb_res.returncode:
                rollback_warns.append(f"{key}: {(rb_res.stderr or rb_res.stdout).strip()[-200:]}")
        say("ROLLED BACK: the new core failed its probe; this Atlas runs on the previous version again.")
        for f in failed:
            say(f"  {f}")
        for w in rollback_warns:
            say(f"  WARN rollback re-wire {w}")
        sys.exit(1)
    _git(brain, "add", "-A")
    _git(brain, "commit", "-q", "-m", f"atlas: update-check core {plan['v_old']} -> {plan['v_new']}")
    for k, v in result.items():
        if v:
            say(f"{k}: {', '.join(v)}")
    for n in notes:
        say(f"agent task {n}")
    if result["conflicts"]:
        say(f"Conflicts need a merge: see _atlas/migrations/{rid}/conflicts/ (merged text with markers, *.upstream). "
            "After merging run `atlas.py core-accept --source <checkout> <file>`.")
    say(f"Applied {plan['v_old']} -> {plan['v_new']}, wired and probed. Rollback id: {rid}.")


def _restore(brain, rdir):
    atlas_dir = os.path.join(brain, "_atlas")
    info = load_json(os.path.join(rdir, "applied.json"), {})
    res = info.get("result", {})
    for rel in res.get("added", []):
        if os.path.exists(os.path.join(atlas_dir, rel)):
            os.remove(os.path.join(atlas_dir, rel))
    bdir = os.path.join(rdir, "core-backup")
    # Remove any files newly added to `_atlas/.base/` that did not exist in the pre-apply `.base/` snapshot
    cur_base = os.path.join(atlas_dir, BASE)
    bak_base = os.path.join(bdir, BASE)
    if os.path.isdir(cur_base) and os.path.isdir(bak_base):
        for dp, _dns, fns in os.walk(cur_base):
            for fn in fns:
                full = os.path.join(dp, fn)
                rel_b = os.path.relpath(full, cur_base)
                if not os.path.exists(os.path.join(bak_base, rel_b)):
                    try:
                        os.remove(full)
                    except OSError:
                        pass
    for dp, _dns, fns in os.walk(bdir):
        for fn in fns:
            full = os.path.join(dp, fn)
            dst = os.path.join(atlas_dir, os.path.relpath(full, bdir))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(full, dst)
    gdir = os.path.join(rdir, "grown-backup")
    if os.path.isdir(gdir):
        for dp, _dns, fns in os.walk(gdir):
            for fn in fns:
                full = os.path.join(dp, fn)
                dst = os.path.join(brain, os.path.relpath(full, gdir))
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(full, dst)
    st_bak = os.path.join(rdir, "state-backup.json")
    if os.path.isfile(st_bak):
        shutil.copy2(st_bak, state_path(brain))
    if info.get("from"):
        set_state(brain, version=info["from"])


def cmd_core_rollback(args):
    _root, brain = paths(args)
    mig_root = os.path.join(brain, "_atlas", "migrations")
    rid_raw = str(args.rollback or "").strip()
    if not rid_raw or os.path.basename(rid_raw) != rid_raw or rid_raw in (".", ".."):
        sys.exit(f"Invalid rollback id: {args.rollback!r}")
    rdir = os.path.join(mig_root, rid_raw)
    if not inside(os.path.realpath(rdir), os.path.realpath(mig_root)):
        sys.exit(f"Invalid rollback id: {args.rollback!r}")
    if not os.path.exists(os.path.join(rdir, "applied.json")):
        sys.exit(f"No applied.json in {rdir}")
    _restore(brain, rdir)
    say(f"Rolled back {rid_raw}. Re-wire each agent (`atlas.py wire --agent … --execute`) and probe.")


def cmd_core_accept(args):
    """After merging a conflict by hand: take the upstream version of these files as the new base."""
    root, brain = paths(args)
    src, cleanup = _resolve_source(brain, getattr(args, "source", None))
    try:
        plan_new = _source_core(src, get_state(brain).get("modules", []))
        for rel in args.files:
            rel = fwd(rel).replace("_atlas/", "", 1) if rel.startswith("_atlas/") else fwd(rel)
            if rel == "ROUTER.md":
                block = _router_core(render(read(os.path.join(src, "core", "templates", "router.md")),
                                            _router_values(brain, root)))
                write(os.path.join(brain, "_atlas", BASE, ROUTER_BASE), block + "\n")
            elif rel in plan_new:
                dst = os.path.join(brain, "_atlas", BASE, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(plan_new[rel][1], dst)
            else:
                say(f"  not in the source core: {rel}")
                continue
            say(f"  accepted: {rel}")
    finally:
        if cleanup:
            shutil.rmtree(cleanup, ignore_errors=True)


# ================================================================= Atlas Dev (maintainers only)

def can_push(url):
    """(True/False, how): does this user have write access to the life-atlas repository?"""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GIT_ASKPASS="echo")
    m = re.match(r"^(?:https://github\.com/|git@github\.com:)([^/]+)/([^/.]+)", url or "")
    if m and shutil.which("gh"):
        res = subprocess.run(["gh", "api", f"repos/{m.group(1)}/{m.group(2)}", "--jq", ".permissions.push"],
                             capture_output=True, text=True, timeout=30, env=env)
        if res.returncode == 0 and res.stdout.strip() in ("true", "false"):
            return res.stdout.strip() == "true", "GitHub API (gh)"
    import tempfile
    tmp = tempfile.mkdtemp(prefix="atlas-push-probe-")
    try:
        subprocess.run(["git", "init", "-q", tmp], capture_output=True, env=env)
        subprocess.run(["git", "-C", tmp, "-c", "user.name=atlas", "-c", "user.email=atlas@localhost", "commit", "-q",
                        "--allow-empty", "-m", "probe"], capture_output=True, env=env)
        res = subprocess.run(["git", "-C", tmp, "push", "--dry-run", "-q", "--", url,
                              "HEAD:refs/heads/atlas-permission-probe"], capture_output=True, text=True, timeout=60,
                             env=env, encoding="utf-8", errors="replace")
        return res.returncode == 0, "git push --dry-run"
    except (OSError, subprocess.SubprocessError):
        return False, "git push --dry-run (failed to run)"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def cmd_dev_check(args):
    _root, brain = paths(args)
    url = args.repo or get_state(brain).get("upstream")
    if not url:
        sys.exit("No repository: pass --repo or set `atlas.py state --set upstream=<url>`.")
    ok, how = can_push(url)
    say(f"push rights to {url}: {'yes' if ok else 'no'} ({how})")
    sys.exit(0 if ok else 2)


DEV_PAGE = """---
summary: Developing Atlas itself: the life-atlas source repository, tests, test Atlas, releases
tags: [project, atlas]
aliases: [Atlas Dev, atlas-dev, life-atlas, Atlas weiterentwickeln, Atlas entwickeln, develop Atlas]
status: active
path: {path}
remote: {url}
---
# Project: Atlas Dev

Stand: {date}. The source of Atlas. This Atlas is user number one: it is never edited in `brain/_atlas/` directly;
changes are made here, tested, released, and then arrive through `/atlas-update` like for everyone else.

## Never miss

- Work only in `{path}` (the repository), never in `brain/_atlas/` of a running Atlas.
- Follow `CONTRIBUTING.md` in the repository: tests (`python -I tests/run.py`) must pass before a push.
- Every change to wiring or hook formats is checked against the official docs listed in `core/adapters.md`.
- A release bumps `core/VERSION`, adds a `CHANGELOG.md` entry and, if grown files need additions, an
  `core/upgrades/<version>.json`.
- Try changes live in the test Atlas first: `python -I dev/sandbox.py` (separate folder, own project/workspace).

## Work

| Task | How |
|---|---|
| Tests | `python -I tests/run.py` |
| Test Atlas (create or update from the working copy) | `python -I dev/sandbox.py`, then open the printed folder as a project |
| Release | `CONTRIBUTING.md` → Release |
| Update this Atlas to the new version | `/atlas-update` |
"""


def cmd_dev_setup(args):
    """Only for people who may push to the life-atlas repository: clone it into ROOT/code and register Atlas Dev."""
    root, brain = paths(args)
    url = args.repo or get_state(brain).get("upstream")
    if not url:
        sys.exit("No repository: pass --repo or set `atlas.py state --set upstream=<url>`.")
    ok, how = can_push(url)
    if not ok:
        say(f"No push rights to {url} ({how}): Atlas Dev is only set up for maintainers. Nothing changed.")
        return
    target = os.path.join(root, "code", "life-atlas")
    page = os.path.join(brain, "projects", "atlas-dev", "README.md")
    say(f"Atlas Dev: push rights confirmed ({how}).")
    say(f"  clone {url} -> {fwd(target)}" if not os.path.isdir(target) else f"  repository already at {fwd(target)}")
    say(f"  project page {fwd(os.path.relpath(page, root))}" + (" (exists, kept)" if os.path.exists(page) else ""))
    if not args.execute:
        say("Dry run. Add --execute.")
        return
    if not os.path.isdir(target):
        res = subprocess.run(["git", "clone", "--", url, target], capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=600)
        if res.returncode:
            sys.exit(f"clone failed: {res.stderr.strip()[:300]}")
    if not os.path.exists(page):
        write(page, DEV_PAGE.format(path="code/life-atlas", url=url, date=dt.date.today().isoformat()))
    set_state(brain, dev={"repo": url, "path": "code/life-atlas"})
    subprocess.run([sys.executable, "-I", "-B", os.path.join(brain, "_atlas", "tools", "atlas.py"), "--root", root,
                    "routes", "--execute"], capture_output=True, text=True)
    _git(brain, "add", "-A")
    _git(brain, "commit", "-q", "-m", "atlas: Atlas Dev set up")
    say("Done. Say 'continue in Atlas Dev' (or 'Atlas weiterentwickeln') and Atlas routes into the repository.")


