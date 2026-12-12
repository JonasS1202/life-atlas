"""Atlas Sport-Coach CLI commands (context, sync, note, zwo, push, simulate, set-profile, field-test, inspect, compare, history)."""
import datetime as dt
import json
import math
import os
import re
import sys
import time

from atlas_lib import cal_engine, cal_sync, coach_connectors, coach_engine, fit_writer, health_engine, pillars_engine
from atlas_lib.cli_core import (
    _age_days, _yaml_quote_scalar, dump_json, fwd, get_state, hook_module,
    load_json, now_iso, paths, read, render, replace_block, say, set_state, write,
)

# ================================================================= coach (Cycling, Running & Strength)

COACH_DURATIONS = coach_engine.COACH_DURATIONS

COACH_DEFAULT_README = """---
summary: Atlas Sport-Coach hub: adaptive Simple-to-Pro athlete profile, macro periodization, 3-epoch power curve, readiness, and activity log
tags: [atlas, sport]
aliases: [Sport Coach, Trainingssteuerung, Radsport Coach, Lauf Coach]
---
# Atlas · Sport-Coach Hub

Stand: {{DATE}}. Native training and physiology hub for {{USER_NAME}} (Cycling, Running & Strength), scaling seamlessly via `depth: auto | simple | standard | pro` in [profile.md](profile.md).

## Architecture & Pages

| Page | Purpose |
|---|---|
| [profile.md](profile.md) | Coaching depth (`auto \\| simple \\| standard \\| pro`), biometrics, cycling & running thresholds (`FTP`, `CP/W'`, `CS/D'`), weekly time budget, bio-rules |
| [playbook.md](playbook.md) | Personal coach notebook & feelings-file: athlete motivation, gut/fueling reality, indoor/sensor setup, empirical dose-response rules & open discovery |
| [macro-plan.md](macro-plan.md) | Season macro periodization (Base, Build, Peak, Taper, Deload) anchored to `[goal]` and `[blocked]` in [../calendar/README.md](../calendar/README.md) |
| [power-curve.md](power-curve.md) | 3-Epoch Mean Maximal Power (`42d` · `90d` · `365d`), PDC Fiber Typology, Multi-Tier Durability (`15/25/35 kJ/kg` + `>CP`) & Running Splits |
| [activities.md](activities.md) | 3-Tier Strava activity log, `W'bal`, torque/cadence, CHO burn, steady `Pw:Hr`, and subjective athlete feedback (`RPE` / feel) |
| [readiness.md](readiness.md) | Daily readiness & recovery log (`RHR`, sleep, soreness, `GREEN/AMBER/RED`) + longitudinal `CTL/ATL/TSB/ACWR` state |
| `workouts/` | Deterministically generated `.zwo` workout files for Hammerhead Karoo / Zwift / Wahoo / Elite trainers |
"""

COACH_DEFAULT_PROFILE = """---
summary: Athlete physiology profile: coaching depth, biometrics, cycling FTP/CP & zones, running CS/D' threshold, weekly time budget, bio-rules
tags: [self, sport]
aliases: [Athletenprofil, FTP, Trainingszonen, Leistungsdaten, Schwellenwerte]
depth: auto
---
# Athlete Profile & Thresholds

Stand: {{DATE}}. Central physiological parameters and scheduling rules for {{USER_NAME}} (`depth: auto | simple | standard | pro`).

## 1. Biometrics & Core Thresholds

| Metric | Value | Notes / Source |
|---|---|---|
| **Biometrie** | {biometrie} | Height & Current Weight |
| **FTP (Cycling)** | {ftp} | Functional Threshold Power |
| **CP & W' (Cycling)** | CP: — W · W': — kJ | 2-param Critical Power & anaerobic work capacity |
| **Max HR / Rest HR** | {hr} | Heart rate & LTHR anchors |
| **VO₂max (est.)** | {vo2max} | Aerobic ceiling |
| **Running Threshold (CS & D')** | — min/km | LT2 / Critical Speed pace anchor |
| **Weekly Time Budget** | {volumen} | Target endurance + strength budget |
| **Athletik & Kraft** | {kraft} | Upper body / core / injury prevention |

## 2. Schedule & Time Windows

- **Weekday Window (Mo–Fr):** {schedule} (Indoor Smart-Trainer / Evening Run / Strength)
- **Weekend Window (Sa–So):** Flexible for long outdoor endurance rides (`2.5–4.5h`) or key race-pace sessions
- **Hard Rule:** Multi-day `[blocked]` entries and timed `[event]` entries in [../calendar/README.md](../calendar/README.md) are strict constraints.

## 3. Learned Coaching Rules & Bio-Feedback

- Document lasting physiological insights here (e.g., indoor cooling limits, nutrition per hour, recovery needs after high-kJ/kg rides, muscular vs. central fatigue patterns).
"""

COACH_DEFAULT_MACRO = """---
summary: Season macro periodization: weekly training phases (Base, Build, Peak, Taper, Deload) and target volume up to A/B goals
tags: [sport, calendar]
updated: {{DATE}}
active_phase: Base
goals_hash: {goals_hash}
---
# Macro Periodization Plan

Stand: {{DATE}}. High-level season roadmap for {{USER_NAME}}, linking `[goal:A/B]` and `[blocked]` dates from [../calendar/README.md](../calendar/README.md) to weekly training blocks.

> **Staleness Contract:** The Coach automatically checks this file before every 14-day workout planning run. If `updated:` is older than `14` days or `goals_hash:` no longer matches the active `[goal]` and multi-day `[blocked]` entries in [../calendar/README.md](../calendar/README.md), the Macro Planner updates this roadmap first.

## 1. Season Goals & Anchors

- Synced with `[goal:A]` and `[goal:B]` in [../calendar/README.md](../calendar/README.md).

## 2. Weekly Periodization Table

| KW | Monday | Phase | Target Volume | Cycling Focus | Running / Strength Focus | Blockers & Notes |
|---|---|---|---|---|---|---|
"""

COACH_DEFAULT_PCURVE = """---
summary: 3-Epoch Cycling Power Curve (42d/90d/365d), CP/W' & PDC Fiber Typology, Multi-Tier kJ/kg Durability, and Running Best Paces
tags: [sport]
updated: {{DATE}}
---
# 3-Epoch Power & Pace Curve

Stand: {{DATE}}. Precomputed peak performance matrix across 3 time horizons (`42d` Current Form · `90d` Meso Block · `365d` Season/All-Time) from Strava 1Hz streams.

## 1. Cycling Mean Maximal Power — Fresh (0 kJ+)

| Duration | 42d (Current) | 90d (Meso) | 365d (Season) | W/kg (42d) |
|---|---|---|---|---|
| **5s** | — | — | — | — |
| **15s** | — | — | — | — |
| **30s** | — | — | — | — |
| **1m** | — | — | — | — |
| **2m** | — | — | — | — |
| **3m** | — | — | — | — |
| **5m** | — | — | — | — |
| **8m** | — | — | — | — |
| **10m** | — | — | — | — |
| **12m** | — | — | — | — |
| **20m** | — | — | — | — |
| **30m** | — | — | — | — |
| **60m** | — | — | — | — |

## 2. Critical Power (`CP / W'`), PDC Decay Slope & Fiber Typology

- **90d CP / W' Model:** `—`
- **PDC Decay Slope & Typology:** `—`

## 3. Multi-Tier Cycling Durability (`>15 / >25 / >35 kJ/kg`, `>5 kJ/kg >CP` & `>1500 kJ`)

| Tier | 5s (90d) | 1m (90d) | 5m (90d) | 20m (90d) | 5m Retention vs. Fresh |
|---|---|---|---|---|---|
| **`>15 kJ/kg`** | — | — | — | — | — |
| **`>25 kJ/kg`** | — | — | — | — | — |
| **`>35 kJ/kg`** | — | — | — | — | — |
| **`>5 kJ/kg >CP`** | — | — | — | — | — |
| **`>1500 kJ`** | — | — | — | — | — |

## 4. Running Best Split Paces & `CS / D'`

| Distance | 42d (Current) | 90d (Meso) | 365d (Season) |
|---|---|---|---|
| **1 km** | — | — | — |
| **3 km** | — | — | — |
| **5 km** | — | — | — |
| **10 km** | — | — | — |
"""

COACH_DEFAULT_ACTIVITIES = """---
summary: 3-Tier Strava activity log, physiological telemetry (NP, IF, W'bal, torque, CHO, HR, MMP peaks), and athlete ride feedback
tags: [sport, log]
updated: {{DATE}}
---
# Activity & Feedback Log (3-Tier History)

Stand: {{DATE}}. Synced via `atlas.py coach sync` and annotated via `atlas.py coach note`.

## Tier 1 · Recent Activities (Last 21 Days — Full Telemetry & Feedback)

*(No synced activities in the last 21 days yet. Run `atlas.py coach sync --execute` after connecting Strava.)*

## Tier 2 · Meso History (Weeks 4–12 — Compact Log)

| Date | Sport | Activity | Duration | Load / NP | HR (Avg/Max) | Feedback |
|---|---|---|---|---|---|---|

## Tier 3 · Macro Block Totals (Weeks 13–52)

| Month / Block | Rides / Runs | Total Hours | Total Work (kJ) | Key Highlights |
|---|---|---|---|---|
"""

COACH_DEFAULT_READINESS = """---
summary: Daily athlete readiness log (morning RHR, sleep, soreness, RPE) and longitudinal CTL/ATL/TSB/ACWR state
tags: [sport, log]
aliases: [Readiness, Erholung, Ruhepuls, Schlaf, Recovery, Tagesform]
updated: {{DATE}}
---
# Athlete Readiness & Systemic Load Log

Stand: {{DATE}}. Part of [Sport-Coach Hub](README.md). Updated deterministically via
`atlas.py coach note --rhr <bpm> --sleep <h> --soreness <1-5> [--rpe <1-10>] [--text "..."]`.

## Daily Readiness & PMC State

| Date | RHR (bpm) | Sleep (h) | RPE (1-10) | Soreness (1-5) | CTL | ATL | TSB | ACWR | Readiness | Notes |
|---|---|---|---|---|---|---|---|---|---|---|
"""

COACH_DEFAULT_PLAYBOOK = """---
summary: Personal athlete playbook & feelings-file: motivation, lifestyle constraints, gut tolerance, indoor setup, empirical rules & coach discovery
tags: [sport, self]
aliases: [Coach Playbook, Feelings-File, Trainer-Notizbuch, Athleten-Wissensbasis]
updated: {{DATE}}
---
# Athlete Playbook & Feelings-File

Stand: {{DATE}}. Living personal coaching dossier for {{USER_NAME}}, maintained autonomously by [Sport-Coach Hub](README.md). Stores qualitative context, empirical dose-response learnings, and answered discovery questions so generic physiology turns into a 1-of-1 individual model.

## 1. Athlete Identity, Motivation & Coaching Contract

- **Why & Inner Drive:** _(open — coach will ask organically)_
- **Preferred Coaching Tone:** Direct, honest, high-accountability (praise clean execution; call out skipped sessions or Zone-2 ego surges clearly).

## 2. Real-World Life, Recovery & Setup Context

- **Sleep & Chronotype Reality:** _(open)_
- **Typical Schedule Saboteurs:** _(open)_
- **Gut Tolerance & Fueling Habits:** _(open)_
- **Indoor Setup, Cooling & Power Sensors:** _(open)_
- **Orthopedic History & Strength Access:** _(open)_
- **Pacing & Race Habits:** _(open)_

## 3. Distilled Empirical Rules & Feelings-File Patterns

<!-- Updated after microcycles/blocks with verified date stamps `(Stand: YYYY-MM-DD)` -->
"""


def _strava_env_path(brain):
    return os.path.join(brain, "_secrets", "strava.env")


def _load_strava_env(brain):
    p = _strava_env_path(brain)
    out = {}
    if not os.path.isfile(p):
        return out
    for line in read(p).splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, _, v = s.partition("=")
        out[k.strip()] = v.strip().strip("\"'")
    return out


def _save_strava_env(brain, env_dict):
    p = _strava_env_path(brain)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    lines = ["# Strava API credentials & OAuth tokens (local only, git-ignored in _secrets/)"]
    pref_keys = ("STRAVA_CLIENT_ID", "STRAVA_CLIENT_SECRET", "STRAVA_BROKER_URL",
                 "STRAVA_ACCESS_TOKEN", "STRAVA_REFRESH_TOKEN", "STRAVA_EXPIRES_AT", "STRAVA_ATHLETE_ID")
    for k in pref_keys:
        if env_dict.get(k):
            lines.append(f"{k}={env_dict[k]}")
    for k, v in sorted(env_dict.items()):
        if k not in pref_keys and v:
            lines.append(f"{k}={v}")
    write(p, "\n".join(lines) + "\n")
    if os.name != "nt":
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass


def _ensure_coach_readiness_link(brain, execute=True):
    """Ensure brain/coach/README.md links readiness.md and playbook.md whenever they exist (prevents check orphan)."""
    readme_path = os.path.join(brain, "coach", "README.md")
    if not os.path.isfile(readme_path):
        return False
    txt = read(readme_path)
    changed = False
    for fname, desc in (
        ("readiness.md", "Daily readiness log (`RHR`, `HRV`, sleep, soreness, `RPE`) & longitudinal `CTL/ATL/TSB/ACWR`"),
        ("playbook.md", "Personal athlete playbook & feelings-file (motivation, lifestyle, empirical dose-response rules)"),
    ):
        fpath = os.path.join(brain, "coach", fname)
        if os.path.isfile(fpath) and fname not in txt:
            changed = True
            row = f"| [{fname}]({fname}) | {desc} |\n"
            if "| [activities.md](activities.md)" in txt:
                txt = txt.replace("| [activities.md](activities.md)", row + "| [activities.md](activities.md)", 1)
            elif "| [power-curve.md](power-curve.md)" in txt:
                lines = txt.splitlines(keepends=True)
                out_l = []
                inserted = False
                for ln in lines:
                    out_l.append(ln)
                    if not inserted and "[power-curve.md](power-curve.md)" in ln:
                        out_l.append(row)
                        inserted = True
                txt = "".join(out_l)
            else:
                txt = txt.rstrip("\n") + f"\n- [{fname}]({fname})\n"
    if changed and execute:
        write(readme_path, txt)
    return changed


def _coach_init(root, brain, hk, execute=True, quiet=False, preserve_existing_profile=False):
    """Scaffold brain/coach/ files, harvest existing athlete thresholds from brain/self/ or areas/, and link INDEX.md."""
    from atlas_lib import cli_update as _cu
    values = _cu._router_values(brain, root)
    coach_dir = os.path.join(brain, "coach")
    workouts_dir = os.path.join(coach_dir, "workouts")
    idx = hk.load_index()
    idx_no_prof = {k: v for k, v in idx.items() if k != "coach/profile.md"}
    prof_path = os.path.join(brain, "coach", "profile.md")
    prof_exists = os.path.isfile(prof_path)
    prof_is_skeleton = (not prof_exists) or (
        not preserve_existing_profile and coach_engine.is_untouched_skeleton_profile(read(prof_path))
    )
    if prof_is_skeleton and prof_exists:
        # Temporarily hide untouched skeleton profile.md so _extract_coach_context harvests from self/ and areas/
        tmp_p = prof_path + ".tmp_init"
        os.replace(prof_path, tmp_p)
        try:
            ctx = hk._extract_coach_context(idx_no_prof)
        finally:
            os.replace(tmp_p, prof_path)
    else:
        ctx = hk._extract_coach_context(idx_no_prof if not prof_exists else idx)
    m_map = {m["label"]: m["value"] for m in ctx.get("metrics", [])}
    ghash = hk.compute_goals_hash()

    prof_filled = render(COACH_DEFAULT_PROFILE, values).format(
        biometrie=m_map.get("Biometrie", "— cm · — kg"),
        ftp=m_map.get("FTP", "275 W"),
        hr=m_map.get("Herzfrequenz", "— bpm"),
        vo2max=m_map.get("VO₂max", "— ml/kg/min"),
        volumen=m_map.get("Volumen", "8–10 h/week"),
        kraft=m_map.get("Athletik & Kraft", "1–3x/week"),
        schedule=ctx.get("schedule") or "—",
    )
    macro_filled = render(COACH_DEFAULT_MACRO, values).format(goals_hash=ghash)
    files = [
        ("coach/README.md", render(COACH_DEFAULT_README, values)),
        ("coach/profile.md", prof_filled),
        ("coach/playbook.md", render(COACH_DEFAULT_PLAYBOOK, values)),
        ("coach/macro-plan.md", macro_filled),
        ("coach/power-curve.md", render(COACH_DEFAULT_PCURVE, values)),
        ("coach/readiness.md", render(COACH_DEFAULT_READINESS, values)),
        ("coach/activities.md", render(COACH_DEFAULT_ACTIVITIES, values)),
    ]
    created = []
    if execute:
        os.makedirs(workouts_dir, exist_ok=True)
    for rel, content in files:
        dst = os.path.join(brain, rel)
        should_write = (not os.path.isfile(dst)) or (
            rel == "coach/profile.md" and not preserve_existing_profile and prof_is_skeleton and bool(m_map)
        )
        if should_write:
            created.append(rel)
            if execute:
                write(dst, content)
    macro_dst = os.path.join(brain, "coach", "macro-plan.md")
    if execute and os.path.isfile(macro_dst):
        m_txt = read(macro_dst)
        if "goals_hash: none" in m_txt and ghash != "none":
            write(macro_dst, m_txt.replace("goals_hash: none", f"goals_hash: {ghash}", 1))
    _ensure_coach_readiness_link(brain, execute=execute)
    linked = _cu._ensure_coach_index_link(brain, execute=execute)
    st = get_state(brain)
    mods = list(st.get("modules", []))
    mod_added = False
    if "coach" not in mods:
        mod_added = True
        if execute:
            mods.append("coach")
            set_state(brain, modules=mods)
    if execute:
        hk.load_index()
    if not quiet:
        say(f"coach init ({'applied' if execute else 'dry-run'}): "
            f"{len(created)} file(s) created ({', '.join(created) or 'already present'}), "
            f"INDEX.md {'linked' if linked else 'ok'}, "
            f"module {'enabled' if mod_added else 'already active'}.")
    return created


def _extract_profile_numbers(brain, hk):
    """Return (ftp_watts, weight_kg) from brain/coach/profile.md with safe numeric fallbacks."""
    prof_path = os.path.join(brain, "coach", "profile.md")
    text = read(prof_path) if os.path.isfile(prof_path) else ""
    pinfo = coach_engine.parse_athlete_profile(text, fallback_ftp=275, fallback_weight=67.0)
    ftp_w = int(pinfo.get("ftp_w") or pinfo.get("cp_w") or 275)
    weight_kg = float(pinfo.get("weight_kg") or 67.0)
    return ftp_w, weight_kg


def _mmp_from_watts(watts):
    """Compute Mean Maximal Power dict for COACH_DURATIONS in O(N) using prefix sums."""
    return coach_engine.mmp_from_watts(watts, durations=COACH_DURATIONS)


def _compute_stream_metrics(
    streams,
    ftp_watts=275,
    weight_kg=67.0,
    sport="cycling",
    cp_watts=None,
    w_prime_j=None,
    device_watts=None,
    title="",
    creatine_flag=None,
    tau_w_mult=1.0,
    hr_max=None,
):
    """Compute full 1Hz physics & physiological stream metrics via coach_engine."""
    return coach_engine.compute_stream_metrics(
        streams,
        ftp_watts=ftp_watts,
        weight_kg=weight_kg,
        sport=sport,
        cp_watts=cp_watts,
        w_prime_j=w_prime_j,
        device_watts=device_watts,
        title=title,
        creatine_flag=creatine_flag,
        tau_w_mult=tau_w_mult,
        hr_max=hr_max,
    )


def _rebuild_coach_markdown_files(brain, activities, ftp_watts=275, weight_kg=67.0):
    """Deterministically regenerate brain/coach/power-curve.md, activities.md, and coach_telemetry.json."""
    today = dt.date.today()
    acts = sorted(
        [a for a in activities if isinstance(a, dict) and a.get("date")],
        key=lambda x: (x.get("date", ""), str(x.get("id", ""))),
        reverse=True,
    )
    prof_path = os.path.join(brain, "coach", "profile.md")
    rdy_path = os.path.join(brain, "coach", "readiness.md")
    pb_path = os.path.join(brain, "coach", "playbook.md")
    dna_path = os.path.join(brain, "coach", "dna.md")
    prof_text = read(prof_path) if os.path.isfile(prof_path) else ""
    rdy_text = read(rdy_path) if os.path.isfile(rdy_path) else ""
    pb_text = read(pb_path) if os.path.isfile(pb_path) else ""
    dna_text = read(dna_path) if os.path.isfile(dna_path) else ""
    bio_store = health_engine.load_biometrics_store(brain)

    telemetry = coach_engine.build_coach_telemetry(
        profile_text=prof_text,
        activities=acts,
        readiness_text=rdy_text,
        strava_connected=os.path.isfile(_strava_env_path(brain)),
        fallback_ftp=ftp_watts,
        fallback_weight=weight_kg,
        today=today,
        dna_text=dna_text,
        playbook_text=pb_text,
        biometrics_store=bio_store,
    )
    curves = telemetry["curves"]
    fresh_ep = curves["fresh"]
    fatig_ep = curves["fatigued_1500kj"]
    dur_ep = curves["durability_tiers"]
    run_ep = curves["run_splits"]
    cp_m = telemetry["cp_model"]
    cs_m = telemetry["cs_model"]
    typ = telemetry["typology"]
    met = telemetry["metabolic"]
    eff_bw = float(telemetry["profile"].get("weight_kg") or weight_kg or 67.0)

    # Persist precomputed telemetry cache for zero-token status/UI inspection
    cache_dir = os.path.join(brain, "_atlas", "cache")
    os.makedirs(cache_dir, exist_ok=True)
    telemetry_cache = {k: v for k, v in telemetry.items() if k != "curves"}
    dump_json(os.path.join(cache_dir, "coach_telemetry.json"), telemetry_cache)

    pc_lines = [
        "---",
        "summary: 4-Epoch Cycling Power Curve (42d/90d/180d/365d, Capability Envelope, Provenance, CP/W', Typology, Multi-Tier Durability) and Running CS/D' Splits",
        "tags: [sport]",
        f"updated: {today.isoformat()}",
        "---",
        "# 4-Epoch Power & Pace Curve",
        "",
        f"Stand: {today.isoformat()}. Precomputed peak performance matrix across 4 horizons (`42d` Current Form · `90d` Meso · `180d` Half-Year · `365d` Season/All-Time).",
        "",
    ]
    cap_state = telemetry.get("capability_state")
    fmt_cap_fn = getattr(coach_engine, "format_capability_envelope_md", None)
    cap_md = fmt_cap_fn(cap_state).strip() if callable(fmt_cap_fn) and cap_state else ""
    if cap_md:
        pc_lines += [cap_md, ""]

    pc_lines += [
        "## 1. Cycling Mean Maximal Power — Fresh (0 kJ+)",
        "",
    ]
    if cp_m.get("valid") and cp_m.get("cp_w"):
        wp_kg = (cp_m["w_prime_kj"] / eff_bw) if cp_m.get("w_prime_kj") and eff_bw > 0 else 0.0
        pc_lines.append(
            f"- **90d Critical Power Model:** `CP = {cp_m['cp_w']} W` ({cp_m['cp_w'] / eff_bw:.2f} W/kg) · "
            f"`W' = {cp_m['w_prime_kj']} kJ` ({wp_kg:.2f} kJ/kg) · `R² = {cp_m['r2']:.4f}`"
        )
    if typ.get("typology") and typ["typology"] != "Unknown":
        pc_lines.append(
            f"- **Muscle Fiber Typology Proxy:** **{typ['typology']}** "
            f"(`P5s/CP = {typ.get('p5s_cp') or '—'}`, `P15s/CP = {typ.get('p15s_cp') or '—'}`, "
            f"PDC decay `b = {typ.get('pdc_b') if typ.get('pdc_b') is not None else '—'}`) — {typ.get('hint') or typ.get('coaching_hint') or ''}"
        )
    if cp_m.get("valid") or (typ.get("typology") and typ["typology"] != "Unknown"):
        pc_lines.append("")

    ep_prov = curves.get("epoch_provenance") or {}
    fmt_badge_fn = getattr(coach_engine, "format_peak_badge", None)
    pc_lines += [
        "| Duration | 42d (Current) | 90d (Meso) | 180d (Half-Yr) | 365d (Season) | All-Time | W/kg (42d) | Peak Provenance |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for dur_lbl, _sec in COACH_DURATIONS:
        r = fresh_ep[dur_lbl]
        v42 = f"{r['42d']} W" if r.get("42d") else "—"
        v90 = f"{r['90d']} W" if r.get("90d") else "—"
        v180 = f"{r['180d']} W" if r.get("180d") else "—"
        v365 = f"{r['365d']} W" if r.get("365d") else "—"
        vall = f"{r['all_time']} W" if r.get("all_time") else "—"
        wkg = f"{r['42d'] / eff_bw:.2f} W/kg" if r.get("42d") and eff_bw > 0 else "—"
        prov_e = (
            (ep_prov.get("90d") or {}).get(dur_lbl)
            or (ep_prov.get("180d") or {}).get(dur_lbl)
            or (ep_prov.get("365d") or {}).get(dur_lbl)
            or (ep_prov.get("all_time") or {}).get(dur_lbl)
        )
        p_badge = fmt_badge_fn(prov_e) if callable(fmt_badge_fn) and prov_e else "—"
        pc_lines.append(f"| **{dur_lbl}** | {v42} | {v90} | {v180} | {v365} | {vall} | {wkg} | {p_badge} |")

    pc_lines += [
        "",
        "## 2. Cycling Durability — Multi-Tier Work (`kJ/kg`, `>CP`) & `> 1500 kJ`",
        "",
        "> Values marked *(submax)* come from Zone-2/tempo rides without a late all-out effort — passive lower bounds, NOT physiological fatigue drops.",
        "",
        "| Duration | Fresh (90d) | `>15 kJ/kg` (90d) | `>25 kJ/kg` (90d) | `>35 kJ/kg` (90d) | `>5 kJ/kg >CP` (90d) | `>1500 kJ` (90d) | Retention (`>1500 kJ`) |",
        "|---|---|---|---|---|---|---|---|",
    ]
    eff_cp_pc = float(telemetry.get("effective_cp_w") or ftp_watts or 275.0)
    tv_5m_pc = ((telemetry.get("seven_pillars") or {}).get("pillar5_durability") or {}).get("tier_5m_validity") or {}

    def _fmt_dur_cell(val_w, dur_key: str, tier_key: str = "") -> str:
        if not val_w:
            return "—"
        if dur_key == "5m" and tier_key in tv_5m_pc:
            return f"{val_w} W" if tv_5m_pc[tier_key].get("verified_max") else f"{val_w} W *(submax)*"
        if dur_key == "5m" and val_w <= eff_cp_pc * 1.03:
            return f"{val_w} W *(submax)*"
        if dur_key == "20m" and val_w <= eff_cp_pc * 0.90:
            return f"{val_w} W *(submax)*"
        return f"{val_w} W"

    for dur_lbl in ("5s", "1m", "5m", "20m"):
        r0 = fresh_ep[dur_lbl]
        rf = fatig_ep[dur_lbl]
        f90_0 = r0.get("90d") or r0.get("180d") or r0.get("42d") or r0.get("365d")
        f90_1500 = rf.get("90d") or rf.get("180d") or rf.get("42d") or rf.get("365d")
        v0 = f"{f90_0} W" if f90_0 else "—"
        t15 = dur_ep["15kj_kg"][dur_lbl].get("90d")
        t25 = dur_ep["25kj_kg"][dur_lbl].get("90d")
        t35 = dur_ep["35kj_kg"][dur_lbl].get("90d")
        tcp = dur_ep["5kj_above_cp_kg"][dur_lbl].get("90d")
        v15 = _fmt_dur_cell(t15, dur_lbl, "15kj_kg")
        v25 = _fmt_dur_cell(t25, dur_lbl, "25kj_kg")
        v35 = _fmt_dur_cell(t35, dur_lbl, "35kj_kg")
        vcp = _fmt_dur_cell(tcp, dur_lbl, "5kj_above_cp_kg")
        v1500 = _fmt_dur_cell(f90_1500, dur_lbl)
        if f90_1500 and f90_0:
            is_submax_1500 = "*(submax)*" in v1500
            ret = "*(submax — untested)*" if is_submax_1500 else f"{(f90_1500 / f90_0) * 100.0:.1f} %"
        else:
            ret = "—"
        pc_lines.append(f"| **{dur_lbl}** | {v0} | {v15} | {v25} | {v35} | {vcp} | {v1500} | {ret} |")

    pc_lines += [
        "",
        "## 3. Running Best Split Paces & Critical Speed (`CS / D'`)",
        "",
    ]
    if cs_m.get("valid") and cs_m.get("cs_mps"):
        vdot_s = f" · `VDOT = {met['running_vdot']}`" if met.get("running_vdot") else ""
        pc_lines.append(
            f"- **90d Critical Speed Model:** `CS = {cs_m['cs_pace_fmt']}` ({cs_m['cs_mps']:.2f} m/s) · "
            f"`D' = {cs_m['d_prime_m']} m` · `R² = {cs_m['r2']:.4f}`{vdot_s}"
        )
        pc_lines.append("")
    elif met.get("running_vdot"):
        pc_lines.append(f"- **Estimated Running VDOT:** `{met['running_vdot']}`")
        pc_lines.append("")

    pc_lines += [
        "| Distance | 42d (Current) | 90d (Meso) | 180d (Half-Yr) | 365d (Season) | All-Time |",
        "|---|---|---|---|---|---|",
    ]
    for d_lbl, disp in (("1km", "1 km"), ("3km", "3 km"), ("5km", "5 km"), ("10km", "10 km")):
        rr = run_ep[d_lbl]
        p42 = rr["42d"][1] if rr.get("42d") else "—"
        p90 = rr["90d"][1] if rr.get("90d") else "—"
        p180 = rr["180d"][1] if rr.get("180d") else "—"
        p365 = rr["365d"][1] if rr.get("365d") else "—"
        pall = rr["all_time"][1] if rr.get("all_time") else "—"
        pc_lines.append(f"| **{disp}** | {p42} | {p90} | {p180} | {p365} | {pall} |")

    yearly_ep = curves.get("yearly") or {}
    if len(yearly_ep) >= 2:
        pc_lines += [
            "",
            "## 4. Multi-Season Yearly Trajectory",
            "",
            "| Year | Sessions | Hours | Work (kJ) | Best 5s | Best 5m | Best 20m | Run 5k |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for yk in sorted(yearly_ep.keys(), reverse=True):
            yv = yearly_ep[yk]
            cyc = yv.get("cycling") or {}
            run_y = yv.get("running") or {}
            pc_lines.append(
                f"| **{yk}** | {yv.get('sessions', 0)} | {yv.get('hours', 0.0):.1f} h | {yv.get('kj', 0)} kJ | "
                f"{(str(cyc['5s']) + ' W') if cyc.get('5s') else '—'} | "
                f"{(str(cyc['5m']) + ' W') if cyc.get('5m') else '—'} | "
                f"{(str(cyc['20m']) + ' W') if cyc.get('20m') else '—'} | "
                f"{run_y.get('5km') or '—'} |"
            )

    write(os.path.join(brain, "coach", "power-curve.md"), "\n".join(pc_lines) + "\n")

    # Refresh optional managed Capability Envelope block inside brain/coach/dna.md without touching user prose
    if cap_md and os.path.isfile(dna_path) and dna_text:
        c_start, c_end = "<!-- atlas:capability:start -->", "<!-- atlas:capability:end -->"
        if c_start in dna_text and c_end in dna_text:
            cap_block = f"{c_start}\n{cap_md}\n{c_end}"
            new_dna = replace_block(dna_text, c_start, c_end, cap_block)
            if new_dna != dna_text:
                write(dna_path, new_dna)

    # 2. Rebuild brain/coach/activities.md (Tier 1: 0-21d, Tier 2: 22-84d, Tier 3: 85-365d)
    tier1, tier2, tier3_buckets = [], [], {}
    for a in acts:
        try:
            adate = dt.date.fromisoformat(a["date"][:10])
        except ValueError:
            continue
        age = (today - adate).days
        if age <= 21:
            tier1.append(a)
        elif age <= 84:
            tier2.append(a)
        elif age <= 365:
            ym = a["date"][:7]
            b = tier3_buckets.setdefault(ym, {"count": 0, "min": 0, "kj": 0, "names": []})
            b["count"] += 1
            b["min"] += int(a.get("duration_min") or 0)
            if coach_engine.is_valid_cycling_power_activity(a):
                b["kj"] += int(a.get("work_kj") or 0)
            if len(b["names"]) < 3 and a.get("name"):
                b["names"].append(a["name"])

    act_lines = [
        "---",
        "summary: 3-Tier Strava activity log, physiological telemetry (NP, IF, W'bal, Torque, CHO, HR, MMP peaks), and athlete feedback",
        "tags: [sport]",
        f"updated: {today.isoformat()}",
        "---",
        "# Activity & Feedback Log (3-Tier History)",
        "",
        f"Stand: {today.isoformat()}. Synced via `atlas.py coach sync` and annotated via `atlas.py coach note`.",
        "",
        "## Tier 1 · Recent Activities (Last 21 Days — Full Telemetry & Feedback)",
        "",
    ]
    if not tier1:
        act_lines.append("*(No activities in the last 21 days.)*")
    for a in tier1:
        sp_low = str(a.get("sport") or "").lower()
        if sp_low == "running":
            sp_ico = "🏃"
        elif sp_low == "strength":
            sp_ico = "🏋️"
        elif any(w in sp_low for w in ("walk", "hike")):
            sp_ico = "🚶"
        elif "swim" in sp_low:
            sp_ico = "🏊"
        elif any(w in sp_low for w in ("yoga", "mobility", "stretch")):
            sp_ico = "🧘"
        elif sp_low == "cycling" or not sp_low:
            sp_ico = "🚴"
        else:
            sp_ico = "🏅"
        valid_pwr = coach_engine.is_valid_cycling_power_activity(a)
        dur_m = a.get("duration_min", 0)
        dist_km = a.get("distance_km", 0)
        elev_m = a.get("elevation_m", 0)
        np_s = f"NP {a['np_w']} W (Avg {a.get('avg_w', '—')} W, IF {a.get('if', '—')}, {a.get('work_kj', 0)} kJ)" if (valid_pwr and a.get("np_w")) else ""
        hr_s = f"HR {a['avg_hr']}/{a.get('max_hr', '—')} bpm" if a.get("avg_hr") else ""
        dec_s = f" · Steady Pw:Hr {a['decoupling_pct']}%" if (valid_pwr and a.get("decoupling_pct") is not None) else ""
        pf = (a.get("peaks_fresh") or {}) if valid_pwr else {}
        p_str = ", ".join(f"{k}: {pf[k]}W" for k in ("5s", "15s", "1m", "5m", "20m") if pf.get(k))
        pfat = (a.get("peaks_fatigued") or {}) if valid_pwr else {}
        pfat_str = ", ".join(f"{k}: {pfat[k]}W" for k in ("5s", "1m", "5m", "20m") if pfat.get(k))
        fb = a.get("feedback") or ""
        fb_disp = "⚠ `[feedback: pending]` — ask athlete 1 check-in question" if fb == "pending" else (fb or "—")
        act_lines.append(f"### {a['date']} · {sp_ico} {a.get('name', 'Workout')} (`strava:{a.get('id', 'local')}`)")
        meta_parts = [f"**Duration:** {dur_m} min"]
        if dist_km:
            meta_parts.append(f"**Dist:** {dist_km:.1f} km ({elev_m} m)")
        if np_s:
            meta_parts.append(f"**Power:** {np_s}")
        if hr_s:
            meta_parts.append(f"**Cardio:** {hr_s}{dec_s}")
        act_lines.append("- " + " · ".join(meta_parts))

        phys_parts = []
        if valid_pwr and a.get("w_bal_min_pct") is not None:
            phys_parts.append(f"**W'bal min:** {a['w_bal_min_pct']}% ({a.get('matches_burned', 0)} matches)")
        if valid_pwr and a.get("avg_torque_nm") is not None:
            phys_parts.append(f"**Torque:** {a['avg_torque_nm']} Nm (peak {a.get('peak_torque_nm', 0)} Nm, F_opt {a.get('f_opt_rpm', 0)} rpm)")
        if valid_pwr and a.get("cho_burn_g") is not None:
            phys_parts.append(f"**Substrate:** ~{a['cho_burn_g']} g CHO / ~{a.get('fat_burn_g', 0)} g Fat (fueling target {a.get('fueling_g_h', 0)} g/h)")
        if a.get("temp_c") is not None:
            phys_parts.append(f"**Temp:** {a['temp_c']} °C" + (" `[thermal drift]`" if a.get("thermal_drift") else ""))
        if a.get("hypoxia_loss_pct"):
            phys_parts.append(f"**Altitude:** {a.get('elev_avg_m')} m (`-{a['hypoxia_loss_pct']}%` hypoxia)")
        if phys_parts:
            act_lines.append("- " + " · ".join(phys_parts))

        if p_str:
            act_lines.append(f"- **Peaks (Fresh):** {p_str}" + (f" | **Fatigued (`>1500 kJ`):** {pfat_str}" if pfat_str else ""))
        if a.get("best_paces"):
            bp_s = ", ".join(
                f"{k}: {(v.get('fmt') if isinstance(v, dict) else v)}"
                for k, v in a["best_paces"].items()
                if (isinstance(v, dict) and v.get("fmt")) or isinstance(v, str)
            )
            if bp_s:
                act_lines.append(f"- **Split Paces:** {bp_s}")
        if a.get("laps"):
            act_lines.append("- **Laps:** " + " | ".join(str(lp) for lp in a["laps"][:8]))
        if isinstance(a.get("execution"), dict) and a["execution"].get("planned_title"):
            ex = a["execution"]
            ex_bits = [f"Score {ex.get('execution_score', 100)}% vs '{ex.get('planned_title')}'"]
            ex_bits += [f"⚠ {br}" for br in (ex.get("breaches") or [])]
            ex_bits += [f"✓ {pr}" for pr in (ex.get("praise") or [])]
            act_lines.append("- **Plan vs. Actual:** " + " · ".join(ex_bits))
        act_lines.append(f"- **Athlete Feedback:** {fb_disp}")
        act_lines.append("")

    act_lines += [
        "## Tier 2 · Meso History (Weeks 4–12 — Compact Log)",
        "",
        "| Date | Sport | Activity | Duration | Load / NP | HR (Avg/Max) | Feedback |",
        "|---|---|---|---|---|---|---|",
    ]
    for a in tier2:
        valid_pwr = coach_engine.is_valid_cycling_power_activity(a)
        ld = f"NP {a['np_w']}W ({a.get('work_kj', 0)}kJ)" if (valid_pwr and a.get("np_w")) else (f"{a.get('distance_km', 0):.1f} km" if a.get("distance_km") else "—")
        hr_c = f"{a['avg_hr']}/{a.get('max_hr', '—')}" if a.get("avg_hr") else "—"
        fb_c = (a.get("feedback") or "—").replace("|", "/").replace("\n", " ")
        act_lines.append(f"| {a['date']} | {a.get('sport', 'cycling')} | {a.get('name', 'Workout')} | {a.get('duration_min', 0)}m | {ld} | {hr_c} | {fb_c} |")

    act_lines += [
        "",
        "## Tier 3 · Macro Block Totals (Weeks 13–52)",
        "",
        "| Month / Block | Rides / Runs | Total Hours | Total Work (kJ) | Key Highlights |",
        "|---|---|---|---|---|",
    ]
    for ym, b in sorted(tier3_buckets.items(), reverse=True):
        hrs = f"{b['min'] / 60.0:.1f} h"
        act_lines.append(f"| **{ym}** | {b['count']} | {hrs} | {b['kj']} kJ | {', '.join(b['names']) or '—'} |")

    write(os.path.join(brain, "coach", "activities.md"), "\n".join(act_lines) + "\n")


def _match_activities_to_calendar(brain, activities):
    """Mark matching `- [ ] YYYY-MM-DD ... [workout:...]` lines in brain/calendar/README.md as `- [x]` and attach feedback tag."""
    cal_path = os.path.join(brain, "calendar", "README.md")
    if not os.path.isfile(cal_path):
        return 0
    with cal_engine.brain_write_lock(brain):
        text = read(cal_path)
        lines = text.splitlines()
        by_date = {}
        for a in activities:
            if isinstance(a, dict) and a.get("date"):
                by_date.setdefault(a["date"][:10], []).append(a)
        matched = 0
        for idx_l, line in enumerate(lines):
            m = re.match(r"^(\s*-\s*)\[([ xX\-])\](\s+)(\d{4}-\d{2}-\d{2})\b(.*)$", line)
            if not m or "[workout" not in m.group(5).lower():
                continue
            d_str = m.group(4)
            if d_str not in by_date:
                continue
            rest = m.group(5)
            m_sub = re.search(r"\[workout:([a-z0-9_-]+)\]", rest, re.I)
            w_sport = m_sub.group(1).lower() if m_sub else ""
            day_cands = by_date[d_str]
            sport_matches = [a for a in day_cands if not w_sport or a.get("sport", "").lower() == w_sport]
            act = sport_matches[0] if sport_matches else day_cands[0]
            changed = False
            if m.group(2) == " ":
                changed = True
            clean_rest, sync_uid = cal_sync.strip_sync_comment(rest)
            sync_suffix = f" <!-- g:{sync_uid} -->" if sync_uid else ""
            fb = act.get("feedback") or ""
            if fb and "[feedback:" not in clean_rest.lower():
                clean_rest = clean_rest.rstrip() + f" [feedback: {fb}]"
                changed = True
            elif fb and fb != "pending" and "[feedback: pending]" in clean_rest.lower():
                clean_rest = re.sub(r"\[feedback:\s*pending\]", f"[feedback: {fb}]", clean_rest, flags=re.I)
                changed = True
            if changed:
                lines[idx_l] = f"{m.group(1)}[x]{m.group(3)}{d_str}{clean_rest}{sync_suffix}"
                matched += 1
        if matched:
            write(cal_path, "\n".join(lines) + ("\n" if text.endswith("\n") else ""))
        return matched


# Default 1-Click Strava OAuth App (stateless token broker; client_secret stays server-side)
DEFAULT_STRAVA_CLIENT_ID = "91804"
DEFAULT_STRAVA_BROKER_URL = "https://bikecoa.ch/api/atlas/strava/token"


def _strava_oauth_config(brain, env_dict=None):
    """Resolve Strava OAuth config (BYO app override -> custom/default stateless Token Broker; zero embedded secrets)."""
    env = env_dict if env_dict is not None else _load_strava_env(brain)
    cid_raw = (env.get("STRAVA_CLIENT_ID") or os.environ.get("ATLAS_STRAVA_CLIENT_ID") or "").strip()
    csec = (env.get("STRAVA_CLIENT_SECRET") or os.environ.get("ATLAS_STRAVA_CLIENT_SECRET") or "").strip()
    if cid_raw and csec:
        return {"client_id": cid_raw, "client_secret": csec, "broker_url": "", "mode": "byo"}
    broker_raw = (env.get("STRAVA_BROKER_URL") or os.environ.get("ATLAS_STRAVA_BROKER_URL") or "").strip()
    if broker_raw.lower() in ("none", "off", "disabled"):
        return {"client_id": cid_raw, "client_secret": "", "broker_url": "", "mode": "unconfigured"}
    broker = broker_raw or DEFAULT_STRAVA_BROKER_URL
    cid = cid_raw or DEFAULT_STRAVA_CLIENT_ID
    return {"client_id": cid, "client_secret": "", "broker_url": broker, "mode": "broker"}


def _strava_refresh_if_needed(brain, env_dict):
    """Refresh Strava OAuth access token via BYO credentials or configured Token Broker."""
    import urllib.parse
    import urllib.request
    exp = int(env_dict.get("STRAVA_EXPIRES_AT") or 0)
    if env_dict.get("STRAVA_ACCESS_TOKEN") and exp > time.time() + 120:
        return env_dict["STRAVA_ACCESS_TOKEN"]
    cfg = _strava_oauth_config(brain, env_dict)
    cid, csec, broker = cfg["client_id"], cfg["client_secret"], cfg["broker_url"]
    rtok = env_dict.get("STRAVA_REFRESH_TOKEN")
    if not rtok:
        return env_dict.get("STRAVA_ACCESS_TOKEN", "")
    if cid and csec:
        data = urllib.parse.urlencode({
            "client_id": cid,
            "client_secret": csec,
            "grant_type": "refresh_token",
            "refresh_token": rtok,
        }).encode("utf-8")
        req = urllib.request.Request("https://www.strava.com/oauth/token", data=data, method="POST")
    elif broker:
        payload = {"grant_type": "refresh_token", "refresh_token": rtok}
        if cid:
            payload["client_id"] = cid
        req = urllib.request.Request(
            broker,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
    else:
        return env_dict.get("STRAVA_ACCESS_TOKEN", "")
    with urllib.request.urlopen(req, timeout=15) as resp:
        res = json.loads(resp.read().decode("utf-8", errors="replace"))
    env_dict["STRAVA_ACCESS_TOKEN"] = res.get("access_token", "")
    env_dict["STRAVA_REFRESH_TOKEN"] = res.get("refresh_token", rtok)
    env_dict["STRAVA_EXPIRES_AT"] = str(res.get("expires_at", int(time.time()) + 21600))
    _save_strava_env(brain, env_dict)
    return env_dict["STRAVA_ACCESS_TOKEN"]


def _coach_sync(
    root,
    brain,
    hk,
    days=90,
    mock_file=None,
    wellness_mock=None,
    google_health_mock=None,
    health_days=None,
    stream_days=180,
    max_stream_fetches=65,
    backfill_peaks=False,
    execute=True,
    quiet=False,
):
    """Sync paginated Strava activities + timestamps + rate-limit-safe 1Hz streams, multi-provider wellness (`biometrics.json` + 30d intraday), & temporal alignment."""
    _coach_init(root, brain, hk, execute=execute, quiet=True)
    ftp_w, weight_kg = _extract_profile_numbers(brain, hk)
    prof_path = os.path.join(brain, "coach", "profile.md")
    prof_info = coach_engine.parse_athlete_profile(
        read(prof_path) if os.path.isfile(prof_path) else "",
        fallback_ftp=ftp_w,
        fallback_weight=weight_kg,
    )
    init_cp = float(prof_info.get("cp_w") or ftp_w)
    init_wp_j = float(prof_info["w_prime_kj"] * 1000.0) if prof_info.get("w_prime_kj") else 20000.0

    act_json_path = os.path.join(brain, "coach", "activities.json")
    existing = load_json(act_json_path, [])
    if not isinstance(existing, list):
        existing = []
    by_id = {str(a.get("id")): a for a in existing if isinstance(a, dict) and a.get("id") is not None}

    conn_stat = coach_connectors.connector_status_summary(brain)
    has_wellness_source = bool(
        wellness_mock
        or google_health_mock
        or conn_stat.get("google_health_connected")
        or conn_stat.get("google_health_needs_renew")
        or conn_stat.get("garmin_connected")
        or conn_stat.get("intervals_connected")
    )

    raw_activities = []
    if mock_file:
        mock_data = load_json(os.path.expanduser(mock_file), [])
        raw_activities = mock_data if isinstance(mock_data, list) else mock_data.get("activities", [])
    else:
        env_dict = _load_strava_env(brain)
        if not env_dict.get("STRAVA_ACCESS_TOKEN") and not env_dict.get("STRAVA_REFRESH_TOKEN"):
            if has_wellness_source:
                raw_activities = []
            else:
                if not quiet:
                    say("strava sync: not connected yet (brain/_secrets/strava.env missing). Run `atlas.py coach auth-strava`.")
                return 0
        else:
            import urllib.request
            token = _strava_refresh_if_needed(brain, env_dict)
            after_ts = int((dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=max(1, int(days or 90)))).timestamp())
            # Paginated multi-year pull (`per_page=200`, `page=1..25`) so 2-5+ seasons load cleanly in 3-6 requests
            for page_i in range(1, 26):
                url = f"https://www.strava.com/api/v3/athlete/activities?after={after_ts}&per_page=200&page={page_i}"
                req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
                with urllib.request.urlopen(req, timeout=25) as resp:
                    page_items = json.loads(resp.read().decode("utf-8", errors="replace"))
                if not isinstance(page_items, list) or not page_items:
                    break
                raw_activities.extend(page_items)
                if len(page_items) < 200:
                    break

    today = dt.date.today()
    stream_cache_dir = os.path.join(brain, "_atlas", "cache", "strava", "streams")
    if execute:
        os.makedirs(stream_cache_dir, exist_ok=True)

    synced_count = 0
    stream_fetches = 0
    synced_streams_mem = {}
    for raw in raw_activities:
        if not isinstance(raw, dict):
            continue
        aid = str(raw.get("id") or "")
        if not aid:
            continue
        s_type = (raw.get("sport_type") or raw.get("type") or "Ride").lower()
        if any(w in s_type for w in ("ride", "cycling", "virtualride", "gravel", "ebike")):
            sport = "cycling"
        elif any(w in s_type for w in ("run", "trailrun", "virtualrun")):
            sport = "running"
        elif any(w in s_type for w in ("weight", "workout", "strength", "crossfit")):
            sport = "strength"
        else:
            sport = s_type

        start_date = (raw.get("start_date_local") or raw.get("date") or today.isoformat())[:10]
        mov_sec = int(raw.get("moving_time") or (raw.get("duration_min", 0) * 60) or 0)
        elap_sec = int(raw.get("elapsed_time") or mov_sec or 0)
        dur_sec = mov_sec or elap_sec
        dur_min = int(round(dur_sec / 60.0))
        dist_km = round(float(raw.get("distance") or (raw.get("distance_km", 0) * 1000.0) or 0.0) / 1000.0, 2)
        elev_m = int(round(float(raw.get("total_elevation_gain") or raw.get("elevation_m") or 0)))

        # Preserve full ISO timestamps & timezone offset for Strava <-> Biometrics temporal alignment
        raw_start_utc = str(raw.get("start_date") or raw.get("start_time_utc") or "").strip()
        raw_start_local = str(raw.get("start_date_local") or raw.get("start_time_local") or "").strip()
        if raw_start_local.endswith("Z"):
            raw_start_local = raw_start_local[:-1]
        utc_off_s = None
        if raw.get("utc_offset") is not None:
            utc_off_s = health_engine.safe_int(raw.get("utc_offset"))
        elif raw.get("utc_offset_s") is not None:
            utc_off_s = health_engine.safe_int(raw.get("utc_offset_s"))
        start_utc_dt = health_engine.parse_iso_utc(raw_start_utc) if raw_start_utc else None
        start_loc_dt = health_engine.parse_local_iso(raw_start_local) if raw_start_local else None
        if utc_off_s is None and start_utc_dt and start_loc_dt:
            utc_off_s = int(round((start_loc_dt - start_utc_dt.replace(tzinfo=None)).total_seconds()))
        if start_utc_dt and not raw_start_local and utc_off_s is not None:
            raw_start_local = health_engine.utc_to_local_iso(start_utc_dt, utc_off_s) or ""
        end_utc_iso = (
            (start_utc_dt + dt.timedelta(seconds=elap_sec)).strftime("%Y-%m-%dT%H:%M:%SZ")
            if (start_utc_dt and elap_sec > 0) else str(raw.get("end_time_utc") or "")
        )

        prev = by_id.get(aid, {})
        if "device_watts" in raw and raw.get("device_watts") is not None:
            device_watts = bool(raw.get("device_watts"))
        elif not mock_file:
            device_watts = bool(raw.get("device_watts", False))
        else:
            device_watts = bool(prev.get("device_watts", sport == "cycling"))

        entry = dict(prev)
        entry.update({
            "id": aid,
            "date": start_date,
            "name": raw.get("name") or prev.get("name") or "Workout",
            "sport": sport,
            "device_watts": device_watts,
            "duration_min": dur_min,
            "distance_km": dist_km,
            "elevation_m": elev_m,
        })
        if "trainer" in raw and raw.get("trainer") is not None:
            entry["indoor"] = bool(raw.get("trainer"))
        elif "indoor" in raw and raw.get("indoor") is not None:
            entry["indoor"] = bool(raw.get("indoor"))
        elif "indoor" in prev:
            entry["indoor"] = bool(prev.get("indoor"))
        if "workout_type" in raw and raw.get("workout_type") is not None:
            entry["workout_type"] = raw.get("workout_type")
        elif "workout_type" in prev:
            entry["workout_type"] = prev.get("workout_type")
        if raw_start_utc:
            entry["start_time_utc"] = raw_start_utc
        if raw_start_local and len(raw_start_local) >= 16:
            entry["start_time_local"] = raw_start_local
        if end_utc_iso:
            entry["end_time_utc"] = end_utc_iso
        if elap_sec > 0:
            entry["elapsed_sec"] = elap_sec
        if mov_sec > 0:
            entry["moving_sec"] = mov_sec
        if utc_off_s is not None:
            entry["utc_offset_s"] = utc_off_s
        if raw.get("timezone"):
            entry["timezone"] = str(raw["timezone"])
        valid_cycling_power = coach_engine.is_valid_cycling_power_activity(entry)
        if valid_cycling_power:
            if raw.get("average_watts") and not entry.get("avg_w"):
                entry["avg_w"] = int(round(float(raw["average_watts"])))
            if raw.get("weighted_average_watts") and not entry.get("np_w"):
                entry["np_w"] = int(round(float(raw["weighted_average_watts"])))
            if raw.get("kilojoules") and not entry.get("work_kj"):
                entry["work_kj"] = int(round(float(raw["kilojoules"])))
        else:
            for stale_k in (
                "avg_w", "np_w", "if", "tss", "work_kj", "work_kj_kg",
                "peaks_fresh", "peaks_fatigued", "peaks_durability",
                "w_bal_min_pct", "matches_burned", "kj_above_cp",
                "decoupling_pct", "steady_decoupling_pct",
                "avg_cadence", "avg_torque_nm", "peak_torque_nm", "f_opt_rpm", "quadrants",
                "cho_burn_g", "fat_burn_g", "fueling_g_h",
            ):
                entry.pop(stale_k, None)
        if raw.get("average_heartrate") and not entry.get("avg_hr"):
            entry["avg_hr"] = int(round(float(raw["average_heartrate"])))
        if raw.get("max_heartrate") and not entry.get("max_hr"):
            entry["max_hr"] = int(round(float(raw["max_heartrate"])))
        if raw.get("average_temp") is not None and entry.get("temp_c") is None:
            entry["temp_c"] = round(float(raw["average_temp"]), 1)
            entry["thermal_drift"] = bool(entry["temp_c"] > 25.0)
        if raw.get("laps") and isinstance(raw["laps"], list):
            entry["laps"] = raw["laps"]

        # Load cached 1Hz stream or rate-limit-safely fetch for recent `<= stream_days` activities
        try:
            act_age_d = (today - dt.date.fromisoformat(start_date)).days
        except ValueError:
            act_age_d = 9999
        s_file = os.path.join(stream_cache_dir, f"{aid}.json")
        streams = None
        if isinstance(raw.get("streams"), dict):
            streams = raw["streams"]
            if execute:
                dump_json(s_file, streams)
        elif os.path.isfile(s_file):
            streams = load_json(s_file, None)
        elif (
            not mock_file
            and sport in ("cycling", "running")
            and dur_min >= 10
            and act_age_d <= int(stream_days or 180)
            and stream_fetches < int(max_stream_fetches or 65)
        ):
            try:
                env_dict = _load_strava_env(brain)
                token = _strava_refresh_if_needed(brain, env_dict)
                import urllib.request
                s_url = (
                    f"https://www.strava.com/api/v3/activities/{aid}/streams"
                    "?keys=watts,heartrate,cadence,velocity_smooth,altitude,temp,time&key_by_type=true"
                )
                req = urllib.request.Request(s_url, headers={"Authorization": f"Bearer {token}"})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    s_raw = json.loads(resp.read().decode("utf-8", errors="replace"))
                    stream_fetches += 1
                    if isinstance(s_raw, dict):
                        streams = {k: (v.get("data", []) if isinstance(v, dict) else v) for k, v in s_raw.items()}
                        if execute:
                            dump_json(s_file, streams)
            except Exception:
                streams = None

        target_sf_v = int(getattr(pillars_engine, "SPIKE_FILTER_VERSION", 2))
        if isinstance(streams, dict):
            synced_streams_mem[aid] = streams
            m_calc = _compute_stream_metrics(
                streams, ftp_watts=ftp_w, weight_kg=weight_kg, sport=sport,
                cp_watts=init_cp, w_prime_j=init_wp_j, device_watts=device_watts,
                title=str(entry.get("name") or ""),
                creatine_flag=prof_info.get("creatine_flag"),
                tau_w_mult=float(prof_info.get("tau_w_mult") or 1.0),
                hr_max=prof_info.get("hr_max"),
            )
            entry.update(m_calc)
            entry["spike_filter_v"] = target_sf_v

        # Preserve or import athlete feedback note
        existing_fb = prev.get("feedback", "")
        strava_note = (raw.get("private_note") or raw.get("description") or raw.get("feedback") or "").strip()
        if existing_fb and existing_fb != "pending":
            entry["feedback"] = existing_fb
        elif strava_note and strava_note != "pending":
            entry["feedback"] = strava_note
        else:
            try:
                age_d = (today - dt.date.fromisoformat(start_date)).days
            except ValueError:
                age_d = 99
            if dur_min >= 15 and 0 <= age_d <= 14:
                entry["feedback"] = "pending"
            else:
                entry["feedback"] = existing_fb or ""

        by_id[aid] = entry
        synced_count += 1

    # Recompute cached 1Hz streams whenever the spike-filter physics version bumps (e.g. v1 -> v2)
    target_sf_v = int(getattr(pillars_engine, "SPIKE_FILTER_VERSION", 2))
    for aid_old, a_old in by_id.items():
        if aid_old in synced_streams_mem:
            continue
        if int(a_old.get("spike_filter_version") or a_old.get("spike_filter_v") or 0) >= target_sf_v:
            continue
        s_old_file = os.path.join(stream_cache_dir, f"{aid_old}.json")
        if not os.path.isfile(s_old_file):
            continue
        st_old = load_json(s_old_file, None)
        if isinstance(st_old, dict):
            synced_streams_mem[aid_old] = st_old
            m_old = _compute_stream_metrics(
                st_old, ftp_watts=ftp_w, weight_kg=weight_kg,
                sport=str(a_old.get("sport") or "cycling"),
                cp_watts=init_cp, w_prime_j=init_wp_j,
                device_watts=a_old.get("device_watts"),
                title=str(a_old.get("name") or ""),
                creatine_flag=prof_info.get("creatine_flag"),
                tau_w_mult=float(prof_info.get("tau_w_mult") or 1.0),
                hr_max=prof_info.get("hr_max"),
            )
            a_old.update(m_old)
            a_old["spike_filter_v"] = target_sf_v

    # Optional priority peak backfill (`--backfill-peaks`): hydrate top-20 highest-intensity historical rides (180d..1095d) lacking 1Hz streams
    backfill_hydrated = 0
    backfill_planned = 0
    if backfill_peaks:
        bf_cands = []
        for aid_bf, a_bf in by_id.items():
            if not isinstance(a_bf, dict) or not str(aid_bf).isdigit():
                continue
            sp_bf = str(a_bf.get("sport") or "").lower()
            if sp_bf not in ("cycling", "running") or int(a_bf.get("duration_min") or 0) < 10:
                continue
            if sp_bf == "cycling" and not coach_engine.is_valid_cycling_power_activity(a_bf):
                continue
            try:
                bf_age = (today - dt.date.fromisoformat(str(a_bf.get("date") or "")[:10])).days
            except ValueError:
                continue
            if not (180 < bf_age <= 1095):
                continue
            s_bf_file = os.path.join(stream_cache_dir, f"{aid_bf}.json")
            if os.path.isfile(s_bf_file):
                continue
            score_bf = (
                float(a_bf.get("np_w") or 0.0),
                float(a_bf.get("avg_w") or 0.0),
                float(a_bf.get("work_kj") or 0.0),
                float(a_bf.get("avg_hr") or 0.0),
            )
            bf_cands.append((score_bf, aid_bf, a_bf))
        bf_cands.sort(key=lambda x: x[0], reverse=True)
        bf_top = bf_cands[:20]
        backfill_planned = len(bf_top)
        if execute and bf_top and not mock_file:
            env_bf = _load_strava_env(brain)
            if env_bf.get("STRAVA_ACCESS_TOKEN") or env_bf.get("STRAVA_REFRESH_TOKEN"):
                import urllib.request
                token_bf = _strava_refresh_if_needed(brain, env_bf)
                for _sc, aid_bf, a_bf in bf_top:
                    if stream_fetches >= int(max_stream_fetches or 65):
                        break
                    try:
                        s_url = (
                            f"https://www.strava.com/api/v3/activities/{aid_bf}/streams"
                            "?keys=watts,heartrate,cadence,velocity_smooth,altitude,temp,time&key_by_type=true"
                        )
                        req = urllib.request.Request(s_url, headers={"Authorization": f"Bearer {token_bf}"})
                        with urllib.request.urlopen(req, timeout=20) as resp:
                            s_raw = json.loads(resp.read().decode("utf-8", errors="replace"))
                        stream_fetches += 1
                        if isinstance(s_raw, dict):
                            streams_bf = {k: (v.get("data", []) if isinstance(v, dict) else v) for k, v in s_raw.items()}
                            dump_json(os.path.join(stream_cache_dir, f"{aid_bf}.json"), streams_bf)
                            synced_streams_mem[aid_bf] = streams_bf
                            m_bf = _compute_stream_metrics(
                                streams_bf, ftp_watts=ftp_w, weight_kg=weight_kg,
                                sport=str(a_bf.get("sport") or "cycling"),
                                cp_watts=init_cp, w_prime_j=init_wp_j,
                                device_watts=a_bf.get("device_watts"),
                                title=str(a_bf.get("name") or ""),
                                creatine_flag=prof_info.get("creatine_flag"),
                                tau_w_mult=float(prof_info.get("tau_w_mult") or 1.0),
                                hr_max=prof_info.get("hr_max"),
                            )
                            a_bf.update(m_bf)
                            a_bf["spike_filter_v"] = target_sf_v
                            backfill_hydrated += 1
                    except Exception:
                        continue

    all_acts = sorted(by_id.values(), key=lambda x: (x.get("date", ""), str(x.get("id", ""))), reverse=True)

    # Calibrate 90d CP/W' and CS/D' from aggregated curves; if CP/W' passes R² >= 0.98, refine Skiba W'bal & >CP durability
    curves_90d = coach_engine.aggregate_epoch_curves(all_acts, today=today)
    mmp_90d = {lbl: curves_90d["fresh"][lbl]["90d"] for lbl, _ in COACH_DURATIONS if curves_90d["fresh"][lbl].get("90d")}
    run_90d = {
        d_lbl: {"sec_per_km": curves_90d["run_splits"][d_lbl]["90d"][0], "fmt": curves_90d["run_splits"][d_lbl]["90d"][1]}
        for d_lbl in ("1km", "3km", "5km", "10km")
        if curves_90d["run_splits"][d_lbl].get("90d")
    }
    cp_sol = coach_engine.solve_cp_w_prime(mmp_90d)
    cs_sol = coach_engine.solve_cs_d_prime(run_90d)
    eff_cp_final = float(cp_sol["cp_w"]) if (cp_sol["valid"] and cp_sol["cp_w"]) else init_cp
    eff_wp_final = float(cp_sol["w_prime_j"]) if (cp_sol["valid"] and cp_sol["w_prime_j"]) else init_wp_j
    eff_cs_final = float(cs_sol["cs_mps"]) if (cs_sol["valid"] and cs_sol["cs_mps"]) else prof_info.get("cs_mps")

    if cp_sol["valid"] and synced_streams_mem:
        tau_sync = coach_engine.resolve_individual_tau_w_mult(
            profile=prof_info,
            activities=all_acts,
            cp_watts=eff_cp_final,
            w_prime_j=eff_wp_final,
            creatine_flag=prof_info.get("creatine_flag"),
            today=today,
        )
        eff_tau_sync = float(tau_sync.get("tau_w_mult") or 1.0)
        for a in all_acts:
            aid = str(a.get("id") or "")
            if aid in synced_streams_mem and coach_engine.is_valid_cycling_power_activity(a):
                a.update(_compute_stream_metrics(
                    synced_streams_mem[aid],
                    ftp_watts=ftp_w,
                    weight_kg=weight_kg,
                    sport="cycling",
                    cp_watts=eff_cp_final,
                    w_prime_j=eff_wp_final,
                    device_watts=a.get("device_watts"),
                    title=str(a.get("name") or ""),
                    creatine_flag=prof_info.get("creatine_flag"),
                    tau_w_mult=eff_tau_sync,
                    hr_max=prof_info.get("hr_max"),
                ))

    # Score Plan-vs-Actual Interval Execution & Z2 Discipline against scheduled calendar workouts
    idx_cal = hk.load_index()
    cal_for_exec = hk.calendar_items(idx_cal, days=30, past_days=min(max(days, 30), 180), include_done=True)
    planned_by_date_sport = {}
    for ci in cal_for_exec:
        if ci.get("kind") == "workout" and isinstance(ci.get("start"), dt.date):
            planned_by_date_sport.setdefault((ci["start"].isoformat(), (ci.get("subkind") or "cycling").lower()), ci)

    for a in all_acts:
        sys_tss, tss_m = coach_engine.compute_activity_load(
            a, profile=prof_info, cs_mps=eff_cs_final, cp_watts=eff_cp_final,
        )
        a["systemic_tss"] = sys_tss
        a["tss_method"] = tss_m
        ad_s = str(a.get("date") or "")[:10]
        asp = str(a.get("sport") or "cycling").lower()
        p_item = planned_by_date_sport.get((ad_s, asp))
        if p_item:
            p_spec = hk.parse_workout_spec(p_item.get("what") or "", subkind=asp, ftp_watts=int(round(eff_cp_final)))
            aid = str(a.get("id") or "")
            s_mem = synced_streams_mem.get(aid)
            if not s_mem:
                sf_p = os.path.join(stream_cache_dir, f"{aid}.json")
                if os.path.isfile(sf_p):
                    s_mem = load_json(sf_p, None)
            w_arr = [float(x or 0.0) for x in ((s_mem or {}).get("watts") or [])] if isinstance(s_mem, dict) else None
            ex_eval = coach_engine.evaluate_workout_execution(
                a, p_item, p_spec, ftp_watts=int(round(eff_cp_final)), watts_stream=w_arr,
            )
            if ex_eval:
                a["execution"] = ex_eval

    # Unified multi-provider wellness sync (Google Health API v4 + Garmin + Intervals -> biometrics.json + 30d intraday)
    rdy_path = os.path.join(brain, "coach", "readiness.md")
    rdy_existing = read(rdy_path) if os.path.isfile(rdy_path) else ""
    existing_rdy_rows = coach_engine.parse_readiness_log(rdy_existing)
    bio_store = health_engine.load_biometrics_store(brain)
    if existing_rdy_rows:
        health_engine.merge_readiness_rows_into_biometrics(bio_store, existing_rdy_rows)

    eff_health_days = int(health_days) if health_days else max(14, min(int(days or 90), 730))
    w_sync = coach_connectors.pull_all_wellness_into_biometrics(
        brain=brain,
        store=bio_store,
        days=eff_health_days,
        intraday_days=min(eff_health_days, 30),
        google_health_mock=google_health_mock,
        wellness_mock=wellness_mock,
        execute=execute,
        today=today,
    )
    wellness_imported = int(w_sync.get("imported_days") or 0)
    wellness_auth_warns = list(w_sync.get("auth_warnings") or [])

    # Exact historical per-day PMC snapshots + Strava <-> Biometrics temporal alignment
    pmc_now = coach_engine.compute_pmc_metrics(
        all_acts, profile=prof_info, cs_mps=eff_cs_final, cp_watts=eff_cp_final, today=today,
    )
    pmc_daily = pmc_now.get("daily_map") or {}
    has_bio_days = bool(bio_store.get("days"))
    if has_bio_days:
        health_engine.align_activities_with_biometrics(all_acts, bio_store, brain=brain)
        merged_all_rows = health_engine.biometrics_to_readiness_rows(bio_store, fallback_rows=existing_rdy_rows)
        for d_iso, day_rec in bio_store["days"].items():
            if not isinstance(day_rec, dict):
                continue
            d_pmc = pmc_daily.get(d_iso)
            if d_pmc:
                day_rec["pmc_snapshot"] = {
                    "ctl": d_pmc["ctl"],
                    "atl": d_pmc["atl"],
                    "tsb": d_pmc["tsb"],
                    "acwr": d_pmc["acwr"],
                }
        for wr in merged_all_rows[:14]:
            d_iso = wr["date"]
            d_pmc = pmc_daily.get(d_iso) or pmc_now
            try:
                d_obj = dt.date.fromisoformat(d_iso)
            except ValueError:
                continue
            ev_d = coach_engine.evaluate_readiness_and_guardrails(
                merged_all_rows, prof_info, d_pmc, all_acts, cal_items=cal_for_exec, today=d_obj,
            )
            bio_sig_d = health_engine.evaluate_biometric_signals(merged_all_rows, profile=prof_info, activities=all_acts, today=d_obj)
            st_d = "RED" if bio_sig_d.get("illness_alert") else ev_d["status"]
            wr["ctl"] = d_pmc["ctl"]
            wr["atl"] = d_pmc["atl"]
            wr["tsb"] = d_pmc["tsb"]
            wr["acwr"] = d_pmc["acwr"]
            wr["status"] = st_d
            if d_iso in bio_store["days"]:
                bio_store["days"][d_iso]["status"] = st_d
        if execute and (wellness_imported > 0 or os.path.isfile(health_engine.biometrics_path(brain))):
            health_engine.save_biometrics_store(brain, bio_store)
            write(rdy_path, coach_engine.render_readiness_markdown(rdy_existing, merged_all_rows, today.isoformat()))
            _ensure_coach_readiness_link(brain, execute=True)

    if execute:
        dump_json(act_json_path, all_acts)
        _rebuild_coach_markdown_files(brain, all_acts, ftp_watts=ftp_w, weight_kg=weight_kg)
        matched = _match_activities_to_calendar(brain, all_acts)
        state_updates = {"last_strava_sync": now_iso()}
        if wellness_imported > 0 or "google_health" in (w_sync.get("providers") or []):
            state_updates["last_health_sync"] = now_iso()
        set_state(brain, **state_updates)
        hk.load_index()
    else:
        matched = 0
    if not quiet:
        pend_cnt = sum(1 for a in all_acts if a.get("feedback") == "pending")
        provs = ",".join(w_sync.get("providers") or [])
        w_bit = f", {wellness_imported} wellness day(s) imported ({provs})" if wellness_imported else ""
        i_bit = f", {w_sync.get('intraday_written', 0)}d intraday cached" if w_sync.get("intraday_written") else ""
        bf_bit = (
            f", {backfill_hydrated}/{backfill_planned} historical peak stream(s) backfilled"
            if backfill_peaks else ""
        )
        say(f"coach sync ({'applied' if execute else 'dry-run'}): {synced_count} activity/ies processed, "
            f"{matched} calendar workout(s) marked [x], {pend_cnt} ride check-in(s) pending{w_bit}{i_bit}{bf_bit}.")
        if "google_health_refresh_expired" in wellness_auth_warns:
            say("  [!] Google Health refresh token expired (7d Testing Mode). Run `atlas.py coach auth-google-health --renew` (1 click) to resume.")
        if "google_health_disallowed_scopes" in wellness_auth_warns:
            say("  [!] Google Health rejected OAuth token (HTTP 403 DISALLOWED_OAUTH_SCOPES: non-Health scopes like Calendar/Drive were bundled). Run `atlas.py coach auth-google-health --renew` (1 click) to mint a clean Health-only token.")
        if "google_health_unauthorized" in wellness_auth_warns or "google_health_permission_denied" in wellness_auth_warns:
            say("  [!] Google Health API authorization failed (HTTP 401/403). Run `atlas.py coach auth-google-health --renew` (1 click) to reconnect.")
    return synced_count


def _coach_note(
    root,
    brain,
    hk,
    date_str=None,
    text=None,
    rpe=None,
    rhr=None,
    sleep_h=None,
    sleep_quality=None,
    soreness=None,
    hrv_rmssd=None,
    weight_kg_in=None,
    leg_pain=None,
    fatigue_7d=None,
    activity_id=None,
    log_workout=False,
    sport=None,
    duration_min=None,
    sick=False,
):
    """Save subjective ride feedback (RPE, feel) and/or daily readiness check-in (RHR, HRV, sleep, soreness, leg_pain, weight, sick)."""
    _coach_init(root, brain, hk, execute=True, quiet=True)
    eff_date = (date_str or dt.date.today().isoformat())[:10]
    ftp_w, weight_kg = _extract_profile_numbers(brain, hk)
    prof_path = os.path.join(brain, "coach", "profile.md")
    prof_text = read(prof_path) if os.path.isfile(prof_path) else ""
    prof_info = coach_engine.parse_athlete_profile(prof_text, fallback_ftp=ftp_w, fallback_weight=weight_kg)

    clean_text = (text or "").strip()
    if rpe is not None and clean_text:
        clean_text = re.sub(r"(?i)^rpe\s*\d+(?:/10)?\s*[:—–-]\s*", "", clean_text).strip()
    clean_sq = (sleep_quality or "").strip() or None
    if rpe is not None and clean_text:
        note_str = f"RPE {rpe}/10 — {clean_text}"
    elif rpe is not None and not clean_text and all(v is None for v in (rhr, sleep_h, clean_sq, soreness, hrv_rmssd, weight_kg_in, leg_pain, fatigue_7d)) and not sick:
        note_str = f"RPE {rpe}/10"
    else:
        note_str = clean_text

    act_json_path = os.path.join(brain, "coach", "activities.json")
    acts = load_json(act_json_path, [])
    if not isinstance(acts, list):
        acts = []

    has_readiness_args = bool(sick) or any(v is not None for v in (rhr, sleep_h, clean_sq, soreness, hrv_rmssd, weight_kg_in, leg_pain, fatigue_7d))
    explicit_manual = bool(log_workout or sport or duration_min)
    # Update activity log when workout feedback (`text` or `rpe` without pure morning check-in / sick log) is provided
    updated_act = False
    matched_sport = (sport or "").strip().lower()
    if (not sick or explicit_manual or activity_id) and (note_str or (rpe is not None and not has_readiness_args) or explicit_manual):
        targets = []
        if activity_id:
            targets = [a for a in acts if isinstance(a, dict) and str(a.get("id", "")) == str(activity_id)]
        else:
            day_acts = [a for a in acts if isinstance(a, dict) and str(a.get("date", ""))[:10] == eff_date]
            if matched_sport:
                day_acts = [a for a in day_acts if str(a.get("sport", "")).lower() == matched_sport]
            if day_acts:
                # Prefer the single longest session of the day so multi-session days do not overwrite sibling activities
                best = max(day_acts, key=lambda x: int(x.get("duration_min") or 0))
                targets = [best]
        for a in targets:
            if note_str:
                a["feedback"] = note_str
            if rpe is not None:
                a["rpe"] = rpe
            if not matched_sport and a.get("sport"):
                matched_sport = str(a["sport"]).lower()
            updated_act = True
        if not updated_act and explicit_manual and not has_readiness_args:
            new_act = {
                "id": f"manual-{eff_date}",
                "date": eff_date,
                "name": "Logged Workout",
                "sport": matched_sport or "cycling",
                "duration_min": int(duration_min or 60),
                "feedback": note_str,
            }
            if rpe is not None:
                new_act["rpe"] = rpe
            acts.insert(0, new_act)
            updated_act = True
        if updated_act:
            dump_json(act_json_path, acts)

        # Only mark calendar workouts `[x]` when annotating an actual workout (NOT on pure morning readiness check-ins!)
        cal_path = os.path.join(brain, "calendar", "README.md")
        is_pure_readiness = has_readiness_args and rpe is None and not updated_act
        if os.path.isfile(cal_path) and note_str and not is_pure_readiness:
            with cal_engine.brain_write_lock(brain):
                cal_txt = read(cal_path)
                lines = cal_txt.splitlines()
                cand_idxs = []
                for i, line in enumerate(lines):
                    m = re.match(r"^(\s*-\s*)\[([ xX\-])\](\s+)(\d{4}-\d{2}-\d{2})\b(.*)$", line)
                    if m and m.group(4) == eff_date and "[workout" in m.group(5).lower():
                        cand_idxs.append((i, m))
                if matched_sport and len(cand_idxs) > 1:
                    sp_cands = [(i, m) for i, m in cand_idxs if f"[workout:{matched_sport}]" in m.group(5).lower()]
                    if sp_cands:
                        cand_idxs = sp_cands
                changed_cal = False
                for i, m in cand_idxs:
                    clean_rest, sync_uid = cal_sync.strip_sync_comment(m.group(5))
                    sync_suffix = f" <!-- g:{sync_uid} -->" if sync_uid else ""
                    if re.search(r"\[feedback:[^\]]*\]", clean_rest, re.I):
                        clean_rest = re.sub(r"\[feedback:[^\]]*\]", f"[feedback: {note_str}]", clean_rest, flags=re.I)
                    else:
                        clean_rest = clean_rest.rstrip() + f" [feedback: {note_str}]"
                    lines[i] = f"{m.group(1)}[x]{m.group(3)}{eff_date}{clean_rest}{sync_suffix}"
                    changed_cal = True
                if changed_cal:
                    write(cal_path, "\n".join(lines) + ("\n" if cal_txt.endswith("\n") else ""))

    # Update brain/coach/readiness.md for morning readiness metrics (or today's RPE, NOT historical Strava ride annotations!)
    rdy_status_msg = ""
    today_iso = dt.date.today().isoformat()
    log_to_readiness = has_readiness_args or (rpe is not None and eff_date >= today_iso)
    if log_to_readiness:
        rdy_path = os.path.join(brain, "coach", "readiness.md")
        rdy_existing = read(rdy_path) if os.path.isfile(rdy_path) else ""
        rows = coach_engine.parse_readiness_log(rdy_existing)
        by_date_r = {r["date"]: r for r in rows}
        cur_row = dict(by_date_r.get(eff_date) or {
            "date": eff_date, "rhr": None, "sleep_h": None, "sleep_quality": None, "rpe": None, "soreness": None,
            "ctl": None, "atl": None, "tsb": None, "acwr": None, "status": "", "notes": "",
        })
        if rhr is not None:
            cur_row["rhr"] = int(rhr)
        if sleep_h is not None:
            cur_row["sleep_h"] = float(sleep_h)
        if clean_sq is not None:
            cur_row["sleep_quality"] = clean_sq
        if rpe is not None:
            cur_row["rpe"] = float(rpe)
        if soreness is not None:
            cur_row["soreness"] = int(soreness)
        if hrv_rmssd is not None:
            cur_row["hrv_rmssd"] = float(hrv_rmssd)
        if weight_kg_in is not None:
            cur_row["weight_kg"] = float(weight_kg_in)
        if leg_pain is not None:
            cur_row["leg_pain"] = int(leg_pain)
            if cur_row.get("soreness") is None:
                cur_row["soreness"] = int(leg_pain)
        if fatigue_7d is not None:
            cur_row["fatigue_7d"] = int(fatigue_7d)
        if sick:
            cur_row["sick"] = True
            if clean_text:
                cur_row["notes"] = clean_text if "[sick]" in clean_text.lower() else f"[sick] {clean_text}"
            else:
                prev_n = str(cur_row.get("notes") or "").strip()
                cur_row["notes"] = prev_n if "[sick]" in prev_n.lower() else (f"[sick] {prev_n}".strip())
        elif clean_text:
            cur_row["notes"] = clean_text
        by_date_r[eff_date] = cur_row
        merged_rows = sorted(by_date_r.values(), key=lambda x: x["date"], reverse=True)

        idx_tmp = hk.load_index()
        cal_items = hk.calendar_items(idx_tmp, days=60, past_days=14, include_done=True)
        pmc = coach_engine.compute_pmc_metrics(acts, profile=prof_info, today=dt.date.today())
        rdy_eval = coach_engine.evaluate_readiness_and_guardrails(
            merged_rows, prof_info, pmc, acts, cal_items=cal_items, today=dt.date.today()
        )
        cur_row["ctl"] = pmc["ctl"]
        cur_row["atl"] = pmc["atl"]
        cur_row["tsb"] = pmc["tsb"]
        cur_row["acwr"] = pmc["acwr"]
        cur_row["status"] = rdy_eval["status"]
        by_date_r[eff_date] = cur_row
        final_rows = sorted(by_date_r.values(), key=lambda x: x["date"], reverse=True)
        write(rdy_path, coach_engine.render_readiness_markdown(rdy_existing, final_rows, dt.date.today().isoformat()))
        _ensure_coach_readiness_link(brain, execute=True)
        # Keep canonical biometrics.json synchronized with manual readiness check-ins (manual subjective always wins)
        bio_n = health_engine.load_biometrics_store(brain)
        if bio_n.get("days") or os.path.isfile(health_engine.biometrics_path(brain)):
            health_engine.merge_readiness_rows_into_biometrics(bio_n, [cur_row])
            d_pmc = (pmc.get("daily_map") or {}).get(eff_date) or pmc
            if eff_date in bio_n.get("days", {}):
                bio_n["days"][eff_date]["pmc_snapshot"] = {
                    "ctl": d_pmc["ctl"], "atl": d_pmc["atl"], "tsb": d_pmc["tsb"], "acwr": d_pmc["acwr"],
                }
                bio_n["days"][eff_date]["status"] = rdy_eval["status"]
            health_engine.save_biometrics_store(brain, bio_n)
        rdy_status_msg = f" [readiness={rdy_eval['status']}, TSB={pmc['tsb']:+.1f}]"

    _rebuild_coach_markdown_files(brain, acts, ftp_watts=ftp_w, weight_kg=weight_kg)
    hk.load_index()
    summary_label = (f"[sick] {note_str}".strip() if (sick and "[sick]" not in note_str.lower()) else note_str) or ", ".join(
        s for s in (
            "[sick]" if sick else "",
            f"RHR {rhr} bpm" if rhr is not None else "",
            f"Sleep {sleep_h}h" if sleep_h is not None else "",
            f"Sleep quality {clean_sq}" if clean_sq is not None else "",
            f"Soreness {soreness}/5" if soreness is not None else "",
        ) if s
    )
    say(f"coach note: saved feedback for {eff_date} -> '{summary_label}'{rdy_status_msg}")


def _coach_zwo(root, brain, hk, date_str=None, days=14):
    """Compile structured cycling workouts from brain/calendar/README.md into .zwo XML files in brain/coach/workouts/."""
    _coach_init(root, brain, hk, execute=True, quiet=True)
    ftp_w, _wkg = _extract_profile_numbers(brain, hk)
    idx = hk.load_index()
    items = hk.calendar_items(idx, days=max(days, 30), past_days=14, include_done=True)
    out_dir = os.path.join(brain, "coach", "workouts")
    os.makedirs(out_dir, exist_ok=True)
    written = []
    for it in items:
        if it.get("kind") != "workout" or (it.get("subkind") or "cycling") != "cycling":
            continue
        ds = it["start"].isoformat()
        if date_str and ds != date_str:
            continue
        if not date_str and not (0 <= it["delta"] <= days):
            continue
        spec = hk.parse_workout_spec(it.get("what", ""), ftp_watts=ftp_w, sport="cycling")
        if not spec.get("has_intervals"):
            continue
        xml_str = hk.compile_zwo_xml(spec, date_str=ds, ftp_watts=ftp_w)
        slug = re.sub(r"[^a-z0-9]+", "-", spec.get("title", "workout").lower()).strip("-") or "workout"
        fname = f"{ds}_{slug}.zwo"
        fpath = os.path.join(out_dir, fname)
        write(fpath, xml_str)
        written.append(fpath)
    if written:
        say(f"coach zwo: generated {len(written)} .zwo file(s) (FTP={ftp_w}W):")
        for p in written:
            say(f"  {fwd(p)}")
    else:
        say("coach zwo: no matching cycling workouts with interval specs found.")
    return written


def _coach_auth_strava(root, brain, args):
    """BYO Strava API App or Token-Broker OAuth flow (via loopback server or --code exchange) for Strava API v3."""
    import urllib.parse
    import urllib.request
    hk = hook_module(brain)
    env_dict = _load_strava_env(brain)
    if getattr(args, "client_id", None):
        env_dict["STRAVA_CLIENT_ID"] = args.client_id.strip()
    if getattr(args, "client_secret", None):
        env_dict["STRAVA_CLIENT_SECRET"] = args.client_secret.strip()
    if getattr(args, "broker_url", None):
        env_dict["STRAVA_BROKER_URL"] = args.broker_url.strip()
    if getattr(args, "access_token", None):
        env_dict["STRAVA_ACCESS_TOKEN"] = args.access_token.strip()
    if getattr(args, "refresh_token", None):
        env_dict["STRAVA_REFRESH_TOKEN"] = args.refresh_token.strip()
        if not env_dict.get("STRAVA_EXPIRES_AT"):
            env_dict["STRAVA_EXPIRES_AT"] = str(int(time.time()) + 21600)
    if env_dict:
        _save_strava_env(brain, env_dict)

    cfg = _strava_oauth_config(brain, env_dict)
    cid, csec, broker = cfg["client_id"], cfg["client_secret"], cfg["broker_url"]

    if getattr(args, "access_token", None) and not getattr(args, "code", None):
        say(f"strava auth: saved credentials and token to {fwd(_strava_env_path(brain))}.")
        return

    code = getattr(args, "code", None)
    if not code:
        if not cid or not (csec or broker):
            say("=== Strava Setup Required (BYO App or Token Broker) ===")
            say("Life-Atlas ships without embedded Strava API secrets. Configure either:")
            say("  1) Own Strava API App (https://www.strava.com/settings/api -> Callback Domain: 127.0.0.1):")
            say("     atlas.py coach auth-strava --client-id <CLIENT_ID> --client-secret <CLIENT_SECRET>")
            say("  2) Optional Token Broker:")
            say("     atlas.py coach auth-strava --client-id <CLIENT_ID> --broker-url https://<your-broker>/strava/token")
            return
        base_url = hk.ensure_oauth_server(start_server=True)
        redirect_uri = f"{base_url}/strava-callback"
        connect_url = f"{base_url}/strava-connect"
        auth_url = (
            f"https://www.strava.com/oauth/authorize?client_id={urllib.parse.quote(cid, safe='')}&response_type=code"
            f"&redirect_uri={urllib.parse.quote(redirect_uri, safe='')}"
            f"&approval_prompt=force&scope=read,activity:read,activity:read_all,profile:read_all"
        )
        if not os.environ.get("ATLAS_NO_CAL_SERVER"):
            try:
                import webbrowser
                webbrowser.open(auth_url)
            except Exception:
                pass
        say(f"=== Strava OAuth Connect Ready ({cfg['mode'].upper()}) ===")
        say(f"Click this link to connect Strava:\n  [🧡 Jetzt mit Strava verbinden]({connect_url})")
        say(f"Direct Strava OAuth URL:\n  {auth_url}")
        return

    if cid and csec:
        data = urllib.parse.urlencode({
            "client_id": cid,
            "client_secret": csec,
            "code": code,
            "grant_type": "authorization_code",
        }).encode("utf-8")
        req = urllib.request.Request("https://www.strava.com/oauth/token", data=data, method="POST")
    elif broker:
        payload = {"grant_type": "authorization_code", "code": code}
        if cid:
            payload["client_id"] = cid
        req = urllib.request.Request(
            broker,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
    else:
        sys.exit("Strava OAuth not configured: pass --client-id and --client-secret (or --broker-url) first.")
    with urllib.request.urlopen(req, timeout=20) as resp:
        res = json.loads(resp.read().decode("utf-8", errors="replace"))
    if cid:
        env_dict["STRAVA_CLIENT_ID"] = cid
    env_dict["STRAVA_ACCESS_TOKEN"] = res.get("access_token", "")
    env_dict["STRAVA_REFRESH_TOKEN"] = res.get("refresh_token", "")
    env_dict["STRAVA_EXPIRES_AT"] = str(res.get("expires_at", int(time.time()) + 21600))
    athlete = res.get("athlete") or {}
    if athlete.get("id"):
        env_dict["STRAVA_ATHLETE_ID"] = str(athlete["id"])
    _save_strava_env(brain, env_dict)
    say(f"strava auth: connected athlete {env_dict.get('STRAVA_ATHLETE_ID', 'ok')} -> {fwd(_strava_env_path(brain))}")
    try:
        _coach_sync(root, brain, hk, days=90, execute=True, quiet=False)
    except Exception as exc:
        say(f"strava auth: initial sync note ({exc})")


def _coach_context(
    root,
    brain,
    hk,
    mode="auto",
    deep_dive=None,
    open_cal=False,
    no_sync=False,
    sync_explicit=False,
    depth_override=None,
    query_text="",
):
    """Assemble and print the Adaptive Simple-to-Pro Context Package for the Atlas Sport-Coach."""
    _coach_init(root, brain, hk, execute=True, quiet=True)
    st = get_state(brain)
    c_state = hk.load_coach_state()
    conn_pre = coach_connectors.connector_status_summary(brain)
    if (c_state["strava_connected"] or conn_pre.get("google_health_connected")) and sync_explicit and not no_sync:
        last_sync = st.get("last_strava_sync") or st.get("last_health_sync")
        age_d = _age_days(last_sync) if last_sync else None
        age_min = (age_d * 1440.0) if age_d is not None else 9999.0
        if age_min >= 30:
            try:
                _coach_sync(root, brain, hk, days=30, execute=True, quiet=True)
                c_state = hk.load_coach_state()
            except Exception:
                pass

    idx = hk.load_index()
    all_cal = hk.calendar_items(idx, days=365, past_days=21, include_done=True)
    macro = hk.parse_macro_plan(cal_items=all_cal)
    eff_mode = mode if mode != "auto" else ("macro" if macro["stale"] else "daily")

    prof_path = os.path.join(brain, "coach", "profile.md")
    rdy_path = os.path.join(brain, "coach", "readiness.md")
    dna_path = os.path.join(brain, "coach", "dna.md")
    pb_path = os.path.join(brain, "coach", "playbook.md")
    prof_text = read(prof_path) if os.path.isfile(prof_path) else ""
    rdy_text = read(rdy_path) if os.path.isfile(rdy_path) else ""
    dna_text = read(dna_path) if os.path.isfile(dna_path) else ""
    pb_text = read(pb_path) if os.path.isfile(pb_path) else ""
    bio_store = health_engine.load_biometrics_store(brain)

    telemetry = coach_engine.build_coach_telemetry(
        profile_text=prof_text,
        activities=c_state.get("activities", []),
        readiness_text=rdy_text,
        cal_items=all_cal,
        strava_connected=bool(c_state.get("strava_connected")),
        explicit_depth=depth_override if depth_override and depth_override != "auto" else None,
        query_text=query_text or "",
        dna_text=dna_text,
        playbook_text=pb_text,
        macro_info=macro,
        biometrics_store=bio_store,
    )
    depth = telemetry["depth"]

    # SIMPLE TIER: Calm, 100% jargon-free output (zero CP/W'/FTP/CTL/RHR/.zwo/Strava nagging)
    if depth == "simple":
        say(coach_engine.format_simple_context_block(
            mode=eff_mode,
            profile_info=telemetry["profile"],
            activities=c_state.get("activities", []),
            cal_items=all_cal,
        ))
        return

    # STANDARD & PRO TIERS
    conn = coach_connectors.connector_status_summary(brain)
    today_d = dt.date.today()
    iso_wk = today_d.isocalendar()[1]
    say(f"=== 1. ATLAS SPORT-COACH CONTEXT (mode: {eff_mode}, depth: {depth}, today: {today_d.strftime('%a')} {today_d.isoformat()} KW {iso_wk:02d}) ===")
    say(f"  Macro Plan: active_phase='{macro['active_phase']}', updated='{macro['updated'] or 'never'}', "
        f"goals_hash='{macro['goals_hash']} -> {macro['current_goals_hash']}', stale={macro['stale']}"
        + (f" ({macro['stale_reason']})" if macro["stale"] else ""))
    if macro["stale"] and eff_mode in ("plan-14d", "macro"):
        say("  [!] STALE MACRO PLAN DETECTED: You MUST update `brain/coach/macro-plan.md` (with current `updated:` and "
            f"`goals_hash: {macro['current_goals_hash']}`) BEFORE writing 14-day workouts in `brain/calendar/README.md`!")
    s_cfg = _strava_oauth_config(brain)
    strava_ready = bool(s_cfg["client_id"] and (s_cfg["client_secret"] or s_cfg["broker_url"]))
    needs_oauth_srv = (
        (not c_state["strava_connected"] and strava_ready)
        or not conn["hammerhead_connected"]
        or bool(conn.get("google_health_needs_renew"))
        or (bool(conn.get("google_health_configured")) and not bool(conn.get("google_health_connected")))
    )
    base_url_ctx = hk.ensure_oauth_server(start_server=needs_oauth_srv)
    if c_state["strava_connected"]:
        say(f"  Strava: connected ({len(c_state['activities'])} cached activities)")
    elif strava_ready:
        import urllib.parse
        connect_url = f"{base_url_ctx}/strava-connect"
        redir = urllib.parse.quote(f"{base_url_ctx}/strava-callback", safe="")
        auth_url = (
            f"https://www.strava.com/oauth/authorize?client_id={urllib.parse.quote(s_cfg['client_id'], safe='')}"
            f"&response_type=code&redirect_uri={redir}&approval_prompt=force"
            "&scope=read,activity:read,activity:read_all,profile:read_all"
        )
        say("  Strava: NOT CONNECTED (OAuth configured). Connect link:")
        say(f"    [🧡 Jetzt mit Strava verbinden]({connect_url})")
        say(f"    Direct OAuth URL: {auth_url}")
    else:
        say("  Strava: NOT CONNECTED (BYO app or broker required) — configure via `atlas.py coach auth-strava --client-id <ID> --client-secret <SECRET>` or `--broker-url <URL>`.")
    hh_status_str = (
        "connected"
        if conn["hammerhead_connected"]
        else f"not connected — 1-Click link (NO API keys needed): `[💛 Karoo verbinden (1-Klick)]({base_url_ctx}/hammerhead-connect)`"
    )
    bio_days_cnt = len(bio_store.get("days") or {})
    if conn.get("google_health_connected"):
        gh_days_s = f", ~{conn['google_health_days_left']}d left" if conn.get("google_health_days_left") is not None else ""
        gh_status_str = f"connected ({bio_days_cnt} bio days{gh_days_s})"
    elif conn.get("google_health_needs_renew"):
        gh_status_str = f"RENEW NEEDED — `[💚 Google Health erneuern (1-Klick)]({base_url_ctx}/google-health-connect)`"
    elif conn.get("google_health_configured"):
        gh_status_str = f"configured — `[💚 Google Health verbinden (1-Klick)]({base_url_ctx}/google-health-connect)`"
    else:
        gh_status_str = "optional (`atlas.py coach auth-google-health`)"
    say(
        f"  Devices & Wellness: Google Health={gh_status_str} | Hammerhead Karoo={hh_status_str} | "
        f"Garmin Connect={'connected' if conn['garmin_connected'] else 'not connected (`atlas.py coach auth-garmin` + `.fit` ready)'} | "
        f"Intervals.icu={'connected' if conn['intervals_connected'] else 'optional'}"
    )
    if conn.get("google_health_needs_renew"):
        if conn.get("google_health_auth_error") == "disallowed_oauth_scopes":
            say(
                f"  [!] GOOGLE HEALTH TOKEN REJECTED (HTTP 403 DISALLOWED_OAUTH_SCOPES — non-Health scopes bundled): Offer 1-click renew directly in chat "
                f"(`[💚 Google Health erneuern (1-Klick)]({base_url_ctx}/google-health-connect)` or on 'jo' run `atlas.py coach auth-google-health --renew`)."
            )
        else:
            say(
                f"  [!] GOOGLE HEALTH TOKEN EXPIRING/EXPIRED (7d Testing Mode): Offer 1-click renew directly in chat "
                f"(`[💚 Google Health erneuern (1-Klick)]({base_url_ctx}/google-health-connect)` or on 'jo' run `atlas.py coach auth-google-health --renew`)."
            )
    say("  On-Demand Pull & 1-Hz Simulation CLI (NEVER compute W'bal/VO2 in your head!):")
    say("    - `atlas.py coach simulate --dsl \"15m WU 55-68%, 3x (13x 30s@388W / 15s@205W) / 4m@150W\" [--prior-kj 1600 --cho-g-h 60]`")
    say("    - `atlas.py coach simulate --solve [all|float-30-15|classic-30-15|hard-start-4x4|shuttle-1-4] [--prior-kj 1782 --cho-g-h 42.5,90 --form-pct 0,-2]`")
    say("    - `atlas.py coach history --months 6 [--year YYYY] [--search \"race\"] [--sport cycling|running]`")
    say("    - `atlas.py coach compare --epoch-a YYYY-MM-DD..YYYY-MM-DD --epoch-b YYYY-MM-DD..YYYY-MM-DD`")
    say("    - `atlas.py coach inspect --date YYYY-MM-DD` (full Biometrics+Workout timeline + on-demand stream fetch!) | `atlas.py coach push --execute` | `atlas.py coach set-profile ... --execute` | `atlas.py coach add-rule --text \"...\" --execute`")

    pend = c_state.get("pending_feedback", [])
    if pend:
        say(f"  [!] PENDING RIDE CHECK-IN ({len(pend)} recent activity/ies without athlete feedback):")
        for p in pend[:3]:
            p_pwr = f", NP {p.get('np_w')}W" if (coach_engine.is_valid_cycling_power_activity(p) and p.get("np_w")) else ""
            say(f"      - {p.get('date')} '{p.get('name')}' ({p.get('duration_min', 0)}m{p_pwr}): "
                f"Ask 1 concise question how it felt (RPE/legs) and save via `atlas.py coach note --date {p.get('date')} --text \"...\"`")

    if depth == "pro":
        say("\n" + coach_engine.format_pro_telemetry_block(telemetry))
    say("\n" + coach_engine.format_seven_pillar_blocks(telemetry))

    def _strip_fm(md_s: str) -> str:
        return re.sub(r"^---\s*\n.*?\n---\s*\n+", "", md_s or "", count=1, flags=re.S).strip()

    def _truncate_clean(txt: str, limit: int, src_rel: str) -> str:
        if len(txt) <= limit:
            return txt
        cut = txt.rfind("\n", 0, limit)
        if cut < int(limit * 0.6):
            cut = txt.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        return txt[:cut].rstrip() + f"\n... [truncated at {cut} chars — read `{src_rel}` for full details]"

    if pb_text.strip():
        say("\n=== 2A. ATHLETE PLAYBOOK & FEELINGS-FILE (brain/coach/playbook.md) ===")
        say(_truncate_clean(_strip_fm(pb_text), 6000, "brain/coach/playbook.md"))

    say("\n=== 2. ATHLETE PROFILE & THRESHOLDS (brain/coach/profile.md) ===")
    if prof_text:
        say(_strip_fm(prof_text))

    say("\n=== 3. MACRO PERIODIZATION (brain/coach/macro-plan.md) ===")
    macro_path = os.path.join(brain, "coach", "macro-plan.md")
    if os.path.isfile(macro_path):
        if eff_mode == "macro" or (macro["stale"] and eff_mode == "plan-14d"):
            say(_strip_fm(read(macro_path)))
        else:
            say(f"Active Phase: {macro['active_phase']} (updated {macro['updated']})")
            wks = macro.get("weeks", [])
            cur_w = macro.get("current_week")
            start_idx = next((idx_w for idx_w, w_item in enumerate(wks) if cur_w and w_item.get("monday") == cur_w.get("monday")), 0)
            horizon_n = 4 if eff_mode in ("daily", "checkin") else 8
            for w in wks[start_idx:start_idx + horizon_n]:
                say(f"  KW {w['kw']} ({w['monday']}): Phase={w['phase']} | Vol={w['hours']} | "
                    f"Cycling={w['cycling']} | Run/Strength={w['running_strength']} | Notes={w['notes']}")

    if eff_mode in ("plan-14d", "macro", "dna"):
        say("\n=== 4. 3-EPOCH POWER & PACE CURVE (brain/coach/power-curve.md) ===")
        pc_path = os.path.join(brain, "coach", "power-curve.md")
        if os.path.isfile(pc_path):
            say(_strip_fm(read(pc_path)))

    say("\n=== 5. CALENDAR HORIZON (brain/calendar/README.md) ===")
    goals = [i for i in all_cal if i["kind"] == "goal" and i["delta"] >= 0 and i["status"] == "open"]
    blk_horizon = 365 if (eff_mode == "macro" or macro["stale"]) else 28
    event_horizon = 7 if eff_mode in ("daily", "checkin") else 14
    blocked = [i for i in all_cal if 0 <= i["delta"] <= blk_horizon and i["status"] == "open"
               and (i["kind"] == "blocked" or (i["kind"] == "event" and i["time"] and i["delta"] <= event_horizon))]
    workouts = [i for i in all_cal if -14 <= i["delta"] <= 14 and i["kind"] == "workout"]
    say("Upcoming Goals (365d):")
    for g in goals:
        say(f"  - {g['start'].isoformat()} (in {g['delta']}d / {g['delta']/7:.1f}w) [goal:{g['subkind'] or 'A'}] {g['what']}")
    if not goals:
        say("  (none)")
    say(f"Blocked & Busy Windows ({blk_horizon}d):")
    for b in blocked:
        span = b["start"].isoformat() if b["start"] == b["end"] else f"{b['start'].isoformat()}..{b['end'].isoformat()}"
        t_s = f" {b['time']}" if b["time"] else ""
        say(f"  - {span}{t_s} [{b['kind']}] {b['what']}")
    if not blocked:
        say("  (none)")
    say("Planned & Recent Calendar Workouts (-14d .. +14d):")
    box_map = {"open": "[ ]", "done": "[x]", "skipped": "[-]"}
    for w in workouts:
        t_s = f" {w['time']}" if w["time"] else ""
        say(f"  - {box_map.get(w['status'], '[ ]')} {w['start'].isoformat()}{t_s} [workout:{w['subkind'] or 'cycling'}] {w['what']}")
    if not workouts:
        say("  (none)")

    say("\n=== 6. ACTIVITY & FEEDBACK LOG (brain/coach/activities.md — Tier 1 Recent; run `atlas.py coach history` for >21d sessions) ===")
    act_md_path = os.path.join(brain, "coach", "activities.md")
    if os.path.isfile(act_md_path):
        act_text = _strip_fm(read(act_md_path))
        if "## Tier 2" in act_text:
            tier1_part = act_text[:act_text.index("## Tier 2")].strip()
            if eff_mode in ("macro", "plan-14d") and "## Tier 3" in act_text:
                say(tier1_part + "\n\n" + act_text[act_text.index("## Tier 3"):].strip())
            else:
                say(tier1_part)
        else:
            say(act_text)

    if eff_mode == "dna":
        say("\n" + coach_engine.build_dna_context_block(
            activities=c_state.get("activities", []),
            telemetry=telemetry,
            dna_snapshot_text=dna_text,
        ))

    if deep_dive:
        say(f"\n=== 7. DEEP-DIVE ACTIVITY ({deep_dive}) ===")
        matches = [a for a in c_state.get("activities", []) if str(a.get("date", ""))[:10] == deep_dive]
        if matches:
            for m_act in matches:
                say(json.dumps(m_act, indent=2, ensure_ascii=False))
        else:
            say(f"  (no activity found on {deep_dive})")


def _coach_auth_hammerhead(root, brain, hk, args):
    """Zero-friction 1-Click OAuth flow (via headless loopback OAuth helper on 127.0.0.1:8765 or --code exchange) for Hammerhead Karoo."""
    env = coach_connectors.load_secret_env(brain, "hammerhead")
    if getattr(args, "client_id", None):
        env["HAMMERHEAD_CLIENT_ID"] = args.client_id.strip()
    if getattr(args, "client_secret", None):
        env["HAMMERHEAD_CLIENT_SECRET"] = args.client_secret.strip()
    if getattr(args, "access_token", None):
        env["HAMMERHEAD_ACCESS_TOKEN"] = args.access_token.strip()
    if getattr(args, "refresh_token", None):
        env["HAMMERHEAD_REFRESH_TOKEN"] = args.refresh_token.strip()
    if env:
        coach_connectors.save_secret_env(brain, "hammerhead", env)

    if getattr(args, "access_token", None) and not getattr(args, "code", None):
        say(f"hammerhead auth: saved credentials to {fwd(coach_connectors.secret_env_path(brain, 'hammerhead'))}.")
        return

    base_url = hk.ensure_oauth_server(start_server=True)
    local_cb = f"{base_url}/hammerhead-callback"
    connect_url = f"{base_url}/hammerhead-connect"
    srv_port = 8765
    try:
        srv_port = int(base_url.rsplit(":", 1)[1])
    except Exception:
        pass
    cfg = coach_connectors.hammerhead_oauth_config(brain, local_redirect_uri=local_cb)

    code = getattr(args, "code", None)
    if not code:
        state = coach_connectors.mint_hammerhead_oauth_state(brain, port=srv_port)
        auth_url = coach_connectors.build_hammerhead_authorize_url(cfg["client_id"], cfg["redirect_uri"], state=state)
        if not os.environ.get("ATLAS_NO_CAL_SERVER"):
            try:
                import webbrowser
                webbrowser.open(auth_url)
            except Exception:
                pass
        say("=== Hammerhead Karoo 1-Click Connect (Ready) ===")
        say(f"Click this link to connect Hammerhead Karoo with 1 click (no API keys or developer app needed):\n  [💛 Jetzt mit Hammerhead Karoo verbinden (1-Klick)]({connect_url})")
        say(f"Direct Hammerhead OAuth URL:\n  {auth_url}")
        return

    ok, msg = coach_connectors.hammerhead_exchange_code(
        brain, code=code, redirect_uri=cfg["redirect_uri"],
        client_id=getattr(args, "client_id", None),
        client_secret=getattr(args, "client_secret", None),
    )
    if not ok:
        sys.exit(f"hammerhead auth failed: {msg}")
    say(f"hammerhead auth: connected -> {fwd(msg)}")


def _coach_auth_google_health(root, brain, hk, args):
    """Chat-First OAuth 2.0 + PKCE loopback connect/renew for Google Health API v4 (`brain/_secrets/google_health.env`)."""
    client_json = getattr(args, "client_json", None)
    login_hint = getattr(args, "login_hint", None) or ""
    if client_json:
        ok_imp, msg_imp = coach_connectors.import_google_health_client_json(brain, client_json, login_hint=login_hint)
        if not ok_imp:
            sys.exit(f"google-health auth: {msg_imp}")
        say(f"google-health auth: imported OAuth client credentials -> {fwd(msg_imp)}")

    env = coach_connectors.load_secret_env(brain, "google_health")
    changed = False
    if getattr(args, "client_id", None):
        env["GOOGLE_HEALTH_CLIENT_ID"] = args.client_id.strip()
        changed = True
    if getattr(args, "client_secret", None):
        env["GOOGLE_HEALTH_CLIENT_SECRET"] = args.client_secret.strip()
        changed = True
    if login_hint:
        env["GOOGLE_HEALTH_LOGIN_HINT"] = login_hint.strip()
        changed = True
    if getattr(args, "access_token", None):
        env["GOOGLE_HEALTH_ACCESS_TOKEN"] = args.access_token.strip()
        changed = True
    if getattr(args, "refresh_token", None):
        env["GOOGLE_HEALTH_REFRESH_TOKEN"] = args.refresh_token.strip()
        env["GOOGLE_HEALTH_REFRESH_ISSUED_AT"] = str(int(time.time()))
        env.pop("GOOGLE_HEALTH_AUTH_ERROR", None)
        changed = True
    if changed:
        coach_connectors.save_secret_env(brain, "google_health", env)

    if getattr(args, "access_token", None) and not getattr(args, "code", None):
        say(f"google-health auth: saved tokens -> {fwd(coach_connectors.secret_env_path(brain, 'google_health'))}")
        return

    base_url = hk.ensure_oauth_server(start_server=True)
    local_cb = getattr(args, "redirect_uri", None) or f"{base_url}/google-health-callback"
    connect_url = f"{base_url}/google-health-connect"
    srv_port = 8765
    try:
        srv_port = int(base_url.rsplit(":", 1)[1])
    except Exception:
        pass
    cfg = coach_connectors.google_health_oauth_config(brain, local_redirect_uri=local_cb)
    if not cfg.get("configured"):
        say("=== Google Health API v4 Setup (0 EUR, Personal Testing Mode) ===")
        say("1. Create/select a Google Cloud project -> enable `Google Health API` (`health.googleapis.com`).")
        say("2. Google Auth Platform -> Audience: `External` + keep status on `Testing` + add your Gmail under `Test users`.")
        say("3. Clients -> `+ Create client` -> Type: `Desktop app` -> Download JSON.")
        say("4. Import once: `atlas.py coach auth-google-health --client-json ~/Downloads/client_secret_*.json --login-hint you@example.com`")
        return

    code = getattr(args, "code", None)
    if not code:
        state, _ver, challenge = coach_connectors.mint_google_health_oauth_state(brain, port=srv_port)
        auth_url = coach_connectors.build_google_health_authorize_url(
            cfg["client_id"], cfg["redirect_uri"], state=state, code_challenge=challenge, login_hint=cfg.get("login_hint", "")
        )
        if not os.environ.get("ATLAS_NO_CAL_SERVER"):
            try:
                import webbrowser
                webbrowser.open(auth_url)
            except Exception:
                pass
        lbl = "Token Renew" if getattr(args, "renew", False) else "1-Click Connect"
        say(f"=== Google Health API v4 ({lbl} Ready) ===")
        say(f"Click this 1-click link (opens Google consent with login_hint, then syncs automatically):\n  [💚 Google Health verbinden / erneuern (1-Klick)]({connect_url})")
        say(f"Direct OAuth URL:\n  {auth_url}")
        return

    ok, msg = coach_connectors.google_health_exchange_code(
        brain,
        code=code,
        redirect_uri=local_cb,
        code_verifier=getattr(args, "verifier", None) or "",
        client_id=getattr(args, "client_id", None),
        client_secret=getattr(args, "client_secret", None),
    )
    if not ok:
        sys.exit(f"google-health auth failed: {msg}")
    say(f"google-health auth: connected -> {fwd(msg)}")
    try:
        _coach_sync(root, brain, hk, days=30, health_days=30, execute=True, quiet=False)
    except Exception as exc:
        say(f"google-health auth: initial sync note ({exc})")


def _coach_auth_garmin(brain, args):
    """Connect Garmin Connect (discards plaintext password immediately, stores session tokens in `_secrets/garmin.env`)."""
    ok, msg = coach_connectors.garmin_authenticate(
        brain,
        email=getattr(args, "email", None) or "",
        password=getattr(args, "password", None) or "",
        mfa_code=getattr(args, "mfa_code", None) or "",
        tokens_json=getattr(args, "tokens_json", None) or "",
    )
    if not ok:
        say(f"garmin auth: {msg}")
        return
    say(f"garmin auth: {msg}")


def _coach_auth_intervals(brain, args):
    """Connect Intervals.icu pure-stdlib REST bridge (`_secrets/intervals.env`)."""
    env = coach_connectors.load_secret_env(brain, "intervals")
    if getattr(args, "athlete_id", None):
        env["INTERVALS_ATHLETE_ID"] = args.athlete_id.strip()
    if getattr(args, "api_key", None):
        env["INTERVALS_API_KEY"] = args.api_key.strip()
    if not (env.get("INTERVALS_ATHLETE_ID") and env.get("INTERVALS_API_KEY")):
        say("intervals auth: pass `--athlete-id <i12345>` and `--api-key <API_KEY>` (saved locally to `brain/_secrets/intervals.env`).")
        return
    p = coach_connectors.save_secret_env(brain, "intervals", env)
    say(f"intervals auth: saved Intervals.icu credentials -> {fwd(p)}")


def _coach_push(root, brain, hk, days=14, execute=True, mock_dir=None, force_recreate=False):
    """Compile `.zwo` + `.fit` files and push/update/delete idempotently on Hammerhead Karoo & Garmin Connect."""
    _coach_init(root, brain, hk, execute=execute, quiet=True)
    ftp_w, weight_kg = _extract_profile_numbers(brain, hk)
    prof_path = os.path.join(brain, "coach", "profile.md")
    prof_info = coach_engine.parse_athlete_profile(
        read(prof_path) if os.path.isfile(prof_path) else "",
        fallback_ftp=ftp_w,
        fallback_weight=weight_kg,
    )
    c_state = hk.load_coach_state()
    curves = coach_engine.aggregate_epoch_curves(c_state.get("activities", []))
    cp_sol = coach_engine.solve_cp_w_prime({lbl: curves["fresh"][lbl]["90d"] for lbl, _ in COACH_DURATIONS if curves["fresh"][lbl].get("90d")})
    run_90d = {d: {"sec_per_km": curves["run_splits"][d]["90d"][0], "fmt": curves["run_splits"][d]["90d"][1]}
               for d in ("1km", "3km", "5km", "10km") if curves["run_splits"][d].get("90d")}
    cs_sol = coach_engine.solve_cs_d_prime(run_90d)
    eff_ftp = int(cp_sol["cp_w"]) if (cp_sol["valid"] and cp_sol["cp_w"]) else ftp_w
    eff_wp_j = float(cp_sol["w_prime_j"]) if (cp_sol["valid"] and cp_sol["w_prime_j"]) else (
        float(prof_info["w_prime_kj"]) * 1000.0 if prof_info.get("w_prime_kj") else 20000.0
    )
    eff_p5m = float(curves["fresh"]["5m"].get("90d") or 0) or None
    eff_cs = float(cs_sol["cs_mps"]) if (cs_sol["valid"] and cs_sol["cs_mps"]) else prof_info.get("cs_mps")
    tau_push = coach_engine.resolve_individual_tau_w_mult(
        profile=prof_info,
        activities=c_state.get("activities", []),
        cp_watts=float(eff_ftp) if eff_ftp else None,
        w_prime_j=eff_wp_j,
        creatine_flag=prof_info.get("creatine_flag"),
    )
    eff_tau_push = float(tau_push.get("tau_w_mult") or 1.0)

    idx = hk.load_index()
    cal_items = hk.calendar_items(idx, days=max(days, 30), past_days=7, include_done=True)
    res = coach_connectors.sync_calendar_workouts_to_devices(
        brain=brain,
        cal_items=cal_items,
        parse_workout_spec_fn=hk.parse_workout_spec,
        compile_zwo_xml_fn=hk.compile_zwo_xml,
        ftp_watts=eff_ftp,
        cs_mps=eff_cs,
        days=days,
        execute=execute,
        mock_dir=mock_dir,
        w_prime_j=eff_wp_j,
        p_5min_w=eff_p5m,
        mass_kg=float(prof_info.get("weight_kg") or weight_kg or 75.0),
        creatine_flag=prof_info.get("creatine_flag"),
        base_tau_w_mult=eff_tau_push,
        force_recreate=force_recreate,
    )
    sup_n = len(res.get("superseded_archived") or [])
    sup_s = f", {sup_n} superseded archived" if sup_n else ""
    say(f"coach push ({'applied' if execute else 'dry-run'}): {len(res['zwo_files'])} .zwo file(s), "
        f"{len(res['fit_files'])} .fit file(s), {len(res['device_actions'])} remote sync op(s){sup_s} "
        f"(anchor={eff_ftp}W, W'={eff_wp_j/1000.0:.1f}kJ).")
    for sr in res.get("sim_reports") or []:
        say(f"  [1Hz-Guard {sr['date']} '{sr['title'][:42]}'] avg={sr['work_block_avg_w']}W | "
            f"W'bal_min={sr['w_bal_min_pct']}% ({sr['w_bal_min_kj']}kJ) | PCr_min={sr['fc_pcr_min_pct']}% | "
            f"t>=90%VO2={sr['time_ge_90_vo2max_min']}m | {sr['stimulus_class']}")
        if sr.get("unparsed_tokens"):
            say(f"    [!] UNPARSED DSL TOKEN(S): {', '.join(sr['unparsed_tokens'])} — check syntax!")
        if sr.get("stimulus_mismatch"):
            say(f"    [!] {sr['stimulus_mismatch']}")
    for act_msg in res["device_actions"]:
        say(f"  - {act_msg}")
    return res


def _parse_float_csv(raw_val, default_val=0.0):
    """Parse either a single float or comma-separated floats (e.g. `42.5,90` or `0,-2`)."""
    if raw_val is None:
        return [float(default_val)]
    if isinstance(raw_val, (int, float)):
        return [float(raw_val)]
    parts = [p.strip().replace(",", ".") for p in str(raw_val).split(",") if p.strip()]
    out = []
    for p in parts:
        try:
            out.append(float(p))
        except ValueError:
            pass
    return out or [float(default_val)]


def _coach_simulate(
    brain,
    hk,
    dsl_spec=None,
    date_str=None,
    prior_kj=0.0,
    prior_sup_kj=0.0,
    cho_g_h="60.0",
    solve_proto=None,
    form_pct="0.0",
    sex=None,
    alt_m=0.0,
    temp_c=None,
    heat_accl_days=0,
    indoor=False,
    drivetrain_loss=0.0,
    cp_override=None,
    wp_override_kj=None,
    mass_override_kg=None,
    run_splits=None,
    grade_csv=None,
    morin_spec=None,
    re_spec=None,
    tau_w_mult_override=None,
    fit_tau_spec=None,
):
    """Run deterministic 1-Hz Chorley W'bal + 1st-order VO2(t) simulation, inverse `--solve` bisection,
    `--fit-tau` individual W'-reconstitution calibration, environment/hardware/pre-fatigue scaling,
    OR Running Equivalence Bridge (`CS/D'`, Minetti, Morin `k_leg`, `RE`)."""
    ftp_w, weight_kg = _extract_profile_numbers(brain, hk)
    prof_p = os.path.join(brain, "coach", "profile.md")
    prof_txt = read(prof_p) if os.path.isfile(prof_p) else ""
    c_state = hk.load_coach_state()
    tel = coach_engine.build_coach_telemetry(prof_txt, c_state.get("activities", []), fallback_ftp=ftp_w, fallback_weight=weight_kg)

    prof = tel.get("profile") or {}
    sp = tel.get("seven_pillars") or {}
    cp_w = float(cp_override) if cp_override else float(tel.get("effective_cp_w") or ftp_w or 275.0)
    wp_j = float(wp_override_kj) * 1000.0 if wp_override_kj else (
        float(tel["effective_w_prime_kj"] * 1000.0) if tel.get("effective_w_prime_kj") else 20000.0
    )
    p5_w = None if (cp_override or wp_override_kj) else (
        float((tel.get("curves", {}).get("fresh", {}).get("5m") or {}).get("90d") or 0) or None
    )
    mass_kg = float(mass_override_kg) if mass_override_kg else float((sp.get("body") or {}).get("mass_kg_7d") or weight_kg or 75.0)
    height_cm = float(prof.get("height_cm") or 180.0)
    v15_drop = (sp.get("pillar5_durability") or {}).get("verified_drop_15kj_pct")
    p2_met = sp.get("pillar2_metabolic") or {}
    p3_kin = sp.get("pillar3_kinetics") or {}
    p4_myo = sp.get("pillar4_myotype") or {}
    p6_loc = sp.get("pillar6_locomotion") or {}
    creatine_flag = prof.get("creatine_flag")
    eff_base_tau = float(tau_w_mult_override) if tau_w_mult_override is not None else float(p3_kin.get("tau_w_mult") or 1.0)
    eff_base_tau = max(0.35, min(2.50, eff_base_tau))
    eff_sex = str(sex or prof.get("sex") or "male").strip().lower()
    if eff_sex in ("f", "w", "weiblich"):
        eff_sex = "female"
    elif eff_sex in ("m", "männlich"):
        eff_sex = "male"
    indoor_off = float(p6_loc.get("indoor_cp_offset_w") if p6_loc.get("indoor_cp_offset_w") is not None else -19.0)

    # Individual W'-Reconstitution (`tau_w_mult`) Inverse Calibration (`--fit-tau "3m=465,2m=150,3m=390"`)
    if fit_tau_spec:
        def _parse_dur_s(tok_d):
            s = str(tok_d or "").strip().lower()
            m_d = re.match(r"^(\d+(?:[.,]\d+)?)\s*(m|min|s|sec)?$", s)
            if not m_d:
                return 0.0
            val = float(m_d.group(1).replace(",", "."))
            unit_s = m_d.group(2) or "s"
            return val * 60.0 if unit_s.startswith("m") else val

        chunks = [c.strip() for c in str(fit_tau_spec).split(",") if c.strip()]
        if len(chunks) != 3 or not all("=" in c for c in chunks):
            sys.exit('coach simulate --fit-tau expects 3 comma-separated `dur=watts` pairs, e.g. `"3m=465,2m=150,3m=390"`')
        parsed_b = []
        for ch in chunks:
            dk, dv = ch.split("=", 1)
            dur_s = _parse_dur_s(dk)
            w_val = float(re.sub(r"[^0-9.,]", "", dv).replace(",", "."))
            parsed_b.append((dur_s, w_val))
        fit = coach_engine.fit_tau_w_mult_from_bouts(
            b1_dur_s=parsed_b[0][0],
            b1_avg_w=parsed_b[0][1],
            rec_dur_s=parsed_b[1][0],
            rec_avg_w=parsed_b[1][1],
            b2_dur_s=parsed_b[2][0],
            b2_avg_w=parsed_b[2][1],
            cp_watts=cp_w,
            w_prime_j=wp_j,
            creatine_flag=creatine_flag,
        )
        say(f"=== INDIVIDUAL W'-RECONSTITUTION CALIBRATION (CP={cp_w:.0f}W | W'={wp_j/1000.0:.1f}kJ | Creatine={creatine_flag}) ===")
        if not fit.get("valid"):
            say(f"  [!] Invalid reconstitution test: {fit.get('reason')}")
            return fit
        say(f"  Bouts: {int(parsed_b[0][0])}s@{parsed_b[0][1]:.0f}W ({fit['w1_depletion_pct']}% W') -> "
            f"{fit['rec_dur_s']}s@{parsed_b[1][1]:.0f}W ({fit['rec_pct_cp']}% CP) -> "
            f"{int(parsed_b[2][0])}s@{parsed_b[2][1]:.0f}W ({fit['w2_reconst_pct']}% W' vs. default {fit['pred_reconst_pct_default']}%)")
        say(f"  Solved: tau_w_mult={fit['tau_w_mult']}x (confidence={fit['confidence']}) | "
            f"Chorley @50%CP: tau_FC={fit['tau_fc_50pct_s']}s, tau_SC={fit['tau_sc_50pct_s']}s")
        if fit.get("warning"):
            say(f"  [!] {fit['warning']}")
        say(f"  Save to profile: `atlas.py coach set-profile --tau-w-mult {fit['tau_w_mult']} --execute`")
        if not solve_proto and not dsl_spec and not date_str:
            return fit
        eff_base_tau = float(fit["tau_w_mult"])

    # Running Equivalence Bridge mode (`--run-splits`, `--grade`, `--morin`, `--re`)
    if run_splits or grade_csv is not None or morin_spec or re_spec:
        run_out = {}
        say(f"=== RUNNING EQUIVALENCE BRIDGE (Mass={mass_kg:.1f}kg | Height={height_cm:.0f}cm) ===")
        if run_splits:
            sp_map = {}
            for tok in str(run_splits).split(","):
                if "=" in tok:
                    dk, dv = tok.split("=", 1)
                    sp_map[dk.strip()] = dv.strip()
            cs_res = coach_engine.solve_running_cs_d_prime(sp_map)
            run_out["cs_model"] = cs_res
            say(f"  OLS CS/D': CS={cs_res.get('cs_mps')} m/s ({cs_res.get('cs_pace_fmt')}) | D'={cs_res.get('d_prime_m')} m | "
                f"R²={cs_res.get('r2')} | MLSS(~95%)={cs_res.get('mlss_pace_fmt')} | LT1(80-85%)={cs_res.get('lt1_pace_range_fmt')}")
        if grade_csv is not None:
            g_vals = _parse_float_csv(grade_csv, 0.0)
            flat_c = coach_engine.minetti_running_cost_j_kg_m(0.0)
            g_rows = []
            for gv in g_vals:
                cr = coach_engine.minetti_running_cost_j_kg_m(gv)
                g_rows.append((gv, cr, round(cr / flat_c * 100.0, 1)))
                say(f"  Minetti C_r(g={gv:+.2f}): {cr:.2f} J/(kg·m) ({cr / flat_c * 100.0:.1f}% of flat {flat_c:.2f})")
            run_out["minetti"] = g_rows
        if morin_spec:
            k_vals = []
            for idx_m, chunk in enumerate(str(morin_spec).split(";")):
                kv = {}
                for part in chunk.split(","):
                    if "=" in part:
                        mk, mv = part.split("=", 1)
                        try:
                            kv[mk.strip().lower()] = float(mv.strip().replace(",", "."))
                        except ValueError:
                            pass
                kl = coach_engine.compute_morin_leg_stiffness(
                    mass_kg=kv.get("m", mass_kg),
                    height_cm=kv.get("h", height_cm),
                    vel_mps=kv.get("v", 4.0),
                    contact_time_s=kv.get("tc", 0.22),
                    flight_time_s=kv.get("tf", 0.14),
                )
                k_vals.append(kl)
                say(f"  Morin k_leg[{idx_m + 1}] (v={kv.get('v', 4.0)}m/s, tc={kv.get('tc', 0.22)}s, tf={kv.get('tf', 0.14)}s): {kl} kN/m")
            if len(k_vals) >= 2 and k_vals[0] and k_vals[-1]:
                drop_pct = round(((k_vals[0] - k_vals[-1]) / k_vals[0]) * 100.0, 1)
                flag_s = " -> GELB-B PERIPHERAL OVERRIDE (postpone HIIT 48h!)" if drop_pct >= 15.0 else ""
                say(f"  k_leg Delta: -{drop_pct:.1f}%{flag_s}")
            run_out["morin_k_leg"] = k_vals
        if re_spec:
            kv = {}
            for part in str(re_spec).split(","):
                if "=" in part:
                    rk, rv = part.split("=", 1)
                    try:
                        kv[rk.strip().lower()] = float(rv.strip().replace(",", "."))
                    except ValueError:
                        pass
            re_v = coach_engine.compute_running_effectiveness(kv.get("v", 4.0), kv.get("p", 300.0), kv.get("m", mass_kg))
            run_out["re_kg_n"] = re_v
            say(f"  Running Effectiveness RE: {re_v} kg/N")
        if not solve_proto and not dsl_spec and not date_str:
            return run_out

    cho_vals = _parse_float_csv(cho_g_h, 60.0)
    form_vals = _parse_float_csv(form_pct, 0.0)
    p_kj = float(prior_kj or 0.0)
    p_sup_kj = float(prior_sup_kj or 0.0)
    e_alt = float(alt_m or 0.0)
    e_temp = float(temp_c) if temp_c is not None else None
    e_accl = int(heat_accl_days or 0)
    e_indoor = bool(indoor)
    e_dt = float(drivetrain_loss or 0.0)
    has_env = bool(p_kj > 0.0 or p_sup_kj > 0.0 or e_alt > 1500.0 or (e_temp is not None and e_temp > 25.0) or e_indoor or e_dt > 0.0)

    def _env_tag():
        parts = []
        if p_sup_kj > 0.0:
            parts.append(f"w_sup={p_sup_kj:.0f}kJ({p_sup_kj / mass_kg:.2f}kJ/kg)")
        if e_alt > 1500.0:
            parts.append(f"alt={e_alt:.0f}m")
        if e_temp is not None and e_temp > 25.0:
            parts.append(f"temp={e_temp:g}C(accl={e_accl}d)")
        if e_indoor:
            parts.append(f"indoor({indoor_off:+.0f}W)")
        if e_dt > 0.0:
            parts.append(f"drivetrain=-{e_dt:g}%")
        if eff_sex == "female":
            parts.append("sex=F")
        return (" [" + ", ".join(parts) + "]") if parts else ""

    # Direct inverse bisection mode (`--solve [all|float-30-15|classic-30-15|hard-start-4x4|shuttle-1-4]`)
    if solve_proto:
        proto_key = str(solve_proto).strip().lower()
        proto_aliases = {
            "all": ["vo2max_float_30_15", "vo2max_classic_30_15", "vo2max_hard_start_4x4", "lactate_shuttle_1_4", "sub_threshold"],
            "float": ["vo2max_float_30_15"],
            "float-30-15": ["vo2max_float_30_15"],
            "30/15": ["vo2max_float_30_15", "vo2max_classic_30_15"],
            "classic-30-15": ["vo2max_classic_30_15"],
            "hard-start": ["vo2max_hard_start_4x4"],
            "hard-start-4x4": ["vo2max_hard_start_4x4"],
            "4x4": ["vo2max_hard_start_4x4"],
            "shuttle": ["lactate_shuttle_1_4"],
            "shuttle-1-4": ["lactate_shuttle_1_4"],
            "1:4": ["lactate_shuttle_1_4"],
            "mlss": ["sub_threshold"],
        }
        selected = proto_aliases.get(proto_key, proto_aliases["all"])
        scenarios = []
        if has_env or any(abs(fv) > 1e-6 for fv in form_vals):
            scenarios.append(("Fresh Baseline", 0.0, 0.0, 60.0, 0.0, False))
        for fv in form_vals:
            if p_kj > 0.0 or p_sup_kj > 0.0:
                for cv in cho_vals:
                    base_l = f"Preload {p_kj:.0f}kJ" if p_kj > 0 else "Preload"
                    lbl = f"{base_l} @ {cv:g}g/h CHO{_env_tag()}" + (f" (Form {fv:+g}%)" if abs(fv) > 1e-6 else "")
                    scenarios.append((lbl, p_kj, p_sup_kj, cv, fv, True))
            else:
                lbl = (f"Condition{_env_tag()}" if has_env else "Fresh") + (f" (Form {fv:+g}%)" if abs(fv) > 1e-6 else "")
                if not has_env and abs(fv) <= 1e-6:
                    lbl = "Fresh Baseline"
                if not scenarios or lbl != "Fresh Baseline":
                    scenarios.append((lbl, 0.0, 0.0, cho_vals[0], fv, True))

        say(f"=== 1-HZ INVERSE PRESCRIPTION SOLVER (Anchor: CP={cp_w:.0f}W | W'={wp_j/1000.0:.1f}kJ | 5m={int(p5_w) if p5_w else '—'}W | Mass={mass_kg:.1f}kg | Sex={eff_sex} | Creatine={creatine_flag} | tau_w_mult={eff_base_tau:.2f}x) ===")
        results = []
        for s_lbl, s_kj, s_sup, s_cho, s_form, apply_env in scenarios:
            rx = coach_engine.solve_individual_interval_prescriptions(
                cp_watts=cp_w,
                w_prime_j=wp_j,
                p_5min_w=p5_w,
                p2_metabolic=p2_met,
                p4_myotype=p4_myo,
                mass_kg=mass_kg,
                prior_kj=s_kj,
                prior_sup_kj=s_sup,
                cho_g_h=s_cho,
                verified_drop_15kj_pct=v15_drop,
                form_pct=s_form,
                creatine_flag=creatine_flag,
                sex=eff_sex,
                elev_m=e_alt if apply_env else 0.0,
                temp_c=e_temp if apply_env else None,
                heat_accl_days=e_accl if apply_env else 0,
                indoor=e_indoor if apply_env else False,
                indoor_cp_offset_w=indoor_off,
                drivetrain_loss_pct=e_dt if apply_env else 0.0,
                base_tau_w_mult=eff_base_tau,
            )
            results.append((s_lbl, rx))
            rec10_sc = round((1.0 - math.exp(-600.0 / max(1.0, rx["tau_sc_50pct_s"]))) * 100.0, 1)
            say(f"\n  [{s_lbl}] CP_eff={rx['cp_eff_w']}W (-{rx['cp_drop_pct']}%) | W'_eff={rx['wp_eff_kj']}kJ (-{rx['wp_drop_pct']}%) | "
                f"tau_FC={rx['tau_fc_50pct_s']}s, tau_SC={rx['tau_sc_50pct_s']}s (10m@50%CP SC={rec10_sc}%) | "
                f"TargetFloor={rx['target_reserve_kj']}kJ | IIx_cap={rx['iix_cap_w']}W")
            for pk in selected:
                item = rx.get(pk) or {}
                if pk == "vo2max_float_30_15":
                    say(f"    • Float 30/15 (3x13): {item['on_w']}W ({item['on_pct']}%) / {item['off_w']}W ({item['off_pct']}%) "
                        f"[avg {item['block_avg_w']}W, W'bal_min={item['w_bal_min_pct']}% ({item['w_bal_min_kj']}kJ), t>=90%VO2={item['t90_min']}m] | DSL: `{item['dsl']}`")
                elif pk == "vo2max_classic_30_15":
                    cap_s = " [IIx-capped -> auto-float]" if item.get("iix_capped") else ""
                    say(f"    • Classic 30/15 (3x13{cap_s}): {item['on_w']}W ({item['on_pct']}%) / {item['off_w']}W ({item['off_pct']}%) "
                        f"[avg {item['block_avg_w']}W, W'bal_min={item['w_bal_min_pct']}% ({item['w_bal_min_kj']}kJ), t>=90%VO2={item['t90_min']}m] | DSL: `{item['dsl']}`")
                elif pk == "vo2max_hard_start_4x4":
                    say(f"    • Hard-Start 4x4m: 45s@{item['start_w']}W ({item['start_pct']}%) -> 3:15m@{item['hold_w']}W ({item['hold_pct']}%) "
                        f"[avg {item['block_avg_w']}W, W'bal_min={item['w_bal_min_pct']}% ({item['w_bal_min_kj']}kJ), PCr_min={item['fc_pcr_min_pct']}%, t>=90%VO2={item['t90_min']}m] | DSL: `{item['dsl']}`")
                elif pk == "lactate_shuttle_1_4":
                    say(f"    • 1:4 Lactate-Shuttle (6x): 1m@{item['over_w']}W ({item['over_pct']}%) / 4m@{item['under_w']}W ({item['under_pct']}%) "
                        f"[W'bal_min={item['w_bal_min_pct']}%] | DSL: `{item['dsl']}`")
                elif pk == "sub_threshold":
                    say(f"    • Sub-Threshold MLSS (4x10m): {item['target_w']}W ({item['target_pct']}%) | DSL: `{item['dsl']}`")
        return results

    raw_dsl = (dsl_spec or "").strip()
    title = "Custom Workout"
    if not raw_dsl and date_str:
        idx = hk.load_index()
        items = hk.calendar_items(idx, days=30, past_days=14, include_done=True)
        for it in items:
            if it.get("kind") == "workout" and isinstance(it.get("start"), dt.date) and it["start"].isoformat() == date_str[:10]:
                raw_dsl = str(it.get("what") or "")
                title = raw_dsl
                break
    # Pure Environment / Pre-Fatigue Effective CP/W' preview when flags are set without `--dsl` or `--solve`
    if not raw_dsl and has_env:
        eff = coach_engine.compute_effective_cp_w_prime(
            cp_watts=cp_w,
            w_prime_j=wp_j,
            mass_kg=mass_kg,
            prior_kj=p_kj,
            prior_sup_kj=p_sup_kj,
            cho_g_h=cho_vals[0],
            verified_drop_15kj_pct=v15_drop,
            form_pct=form_vals[0],
            sex=eff_sex,
            elev_m=e_alt,
            temp_c=e_temp,
            heat_accl_days=e_accl,
            indoor=e_indoor,
            indoor_cp_offset_w=indoor_off,
            drivetrain_loss_pct=e_dt,
            base_tau_w_mult=eff_base_tau,
        )
        t_fc, t_sc = coach_engine.chorley_recovery_taus(50.0, tau_mult=eff["tau_w_mult"])
        rec10 = round((1.0 - math.exp(-600.0 / t_sc)) * 100.0, 1)
        say(f"=== EFFECTIVE CP / W' SCENARIO{_env_tag()} ===")
        say(f"  Anchor: CP={cp_w:.0f}W | W'={wp_j/1000.0:.1f}kJ | Mass={mass_kg:.1f}kg | Sex={eff_sex}")
        say(f"  Effective: CP_eff={eff['cp_eff_w']:.1f}W (-{eff['cp_drop_pct']}%) | W'_eff={eff['wp_eff_j']/1000.0:.1f}kJ (-{eff['wp_drop_pct']}%)")
        say(f"  Chorley @50%CP: tau_FC={t_fc:.1f}s, tau_SC={t_sc:.1f}s (tau_mult={eff['tau_w_mult']}x; 10m SC recovery={rec10}%)")
        return eff
    if not raw_dsl:
        sys.exit("coach simulate requires `--dsl \"...\"`, `--date YYYY-MM-DD`, `--solve`, environment flags, or `--run-splits`/`--grade`/`--morin`")

    spec = hk.parse_workout_spec(raw_dsl, subkind="cycling", ftp_watts=int(round(cp_w)))
    title = str(spec.get("title") or title)
    w_arr, wb_arr = coach_engine.expand_spec_to_1hz_watts(spec, cp_watts=cp_w)
    if not w_arr:
        sys.exit(f"coach simulate: could not parse cycling segments from {raw_dsl!r}")

    sim = coach_engine.simulate_workout_stream(
        watts=w_arr,
        cp_watts=cp_w,
        w_prime_j=wp_j,
        p_5min_w=p5_w,
        mass_kg=mass_kg,
        prior_kj=p_kj,
        prior_sup_kj=p_sup_kj,
        cho_g_h=cho_vals[0],
        verified_drop_15kj_pct=v15_drop,
        title=title,
        work_block_watts=wb_arr,
        form_pct=form_vals[0],
        creatine_flag=creatine_flag,
        sex=eff_sex,
        elev_m=e_alt,
        temp_c=e_temp,
        heat_accl_days=e_accl,
        indoor=e_indoor,
        indoor_cp_offset_w=indoor_off,
        drivetrain_loss_pct=e_dt,
        base_tau_w_mult=eff_base_tau,
    )
    say(f"=== 1-HZ BIOPHYSICAL WORKOUT SIMULATION ({title}) ===")
    say(f"  Input Anchor: CP={cp_w:.0f}W | W'={wp_j/1000.0:.1f}kJ | 5m={int(p5_w) if p5_w else '—'}W | Mass={mass_kg:.1f}kg | Sex={eff_sex} | Creatine={creatine_flag} | tau_w_mult={eff_base_tau:.2f}x")
    if spec.get("unparsed_tokens"):
        say(f"  [!] UNPARSED DSL TOKEN(S): {', '.join(spec['unparsed_tokens'])} — check workout syntax!")
    if has_env or abs(form_vals[0]) > 1e-6:
        form_s = f", form={form_vals[0]:+g}%" if abs(form_vals[0]) > 1e-6 else ""
        say(f"  Pre-Fatigue Applied: prior_kj={sim['pre_fatigue_kj']:.0f}kJ @ {sim['cho_g_h']:.0f}g/h CHO{_env_tag()}{form_s} -> "
            f"CP_eff={sim['cp_eff_w']}W (-{sim['cp_drop_pct']}%), W'_eff={sim['wp_eff_kj']}kJ (-{sim['wp_drop_pct']}%), tau_mult={sim['tau_w_mult']}x")
    say(f"  Duration: {sim['duration_min']} min | Session Avg: {sim['avg_w']}W | Work-Block Avg: {sim['work_block_avg_w']}W | "
        f"Total Work: {sim['total_kj']:.0f} kJ ({sim['kj_above_cp']} kJ > CP)")
    say(f"  Chorley Bi-Exp W'bal: min={sim['w_bal_min_pct']}% ({sim['w_bal_min_kj']} kJ left) | Fast PCr/Myo Pool min={sim['fc_pcr_min_pct']}% | "
        f"tau_FC={sim['tau_fc_50pct_s']}s, tau_SC={sim['tau_sc_50pct_s']}s")
    say(f"  1st-Order VO2(t) Kinetics: Time >=90% VO2max = {sim['time_ge_90_vo2max_min']} min | Peak VO2 = {sim['peak_vo2_pct']}%")
    say(f"  Stimulus Class: {sim['stimulus_class']}")
    if sim.get("stimulus_mismatch"):
        say(f"  [!] {sim['stimulus_mismatch']}")
    return sim


def _coach_set_profile(
    root,
    brain,
    hk,
    rhr=None,
    hr_max=None,
    weight=None,
    kfa=None,
    creatine=None,
    age=None,
    sex=None,
    tau_w_mult=None,
    working_cp=None,
    working_w_prime=None,
    working_cp_source=None,
    working_cp_ttl=None,
    working_cp_note=None,
    indoor_cp_offset=None,
    cda_drops=None,
    bike_weight=None,
    auto_accept_field_tests=None,
    execute=False,
):
    """Atomic token-saving helper to update biometric/calibration/working-anchor fields in `brain/coach/profile.md`."""
    _coach_init(root, brain, hk, execute=execute, quiet=True)
    prof_p = os.path.join(brain, "coach", "profile.md")
    if not os.path.isfile(prof_p):
        sys.exit("brain/coach/profile.md not found — run `atlas.py coach context --init --execute` first")
    txt = read(prof_p)
    today_d = dt.date.today()
    today_iso = today_d.isoformat()
    changes = []

    def _upsert_fm(content, key, val_str):
        m_fm = re.match(r"^---\n(.*?)\n---\n", content, flags=re.S)
        if not m_fm:
            return f"---\n{key}: {val_str}\n---\n" + content
        fm_body = m_fm.group(1)
        if re.search(rf"(?im)^{re.escape(key)}\s*:", fm_body):
            fm_new = re.sub(rf"(?im)^{re.escape(key)}\s*:.*$", f"{key}: {val_str}", fm_body)
        else:
            fm_new = fm_body.rstrip("\n") + f"\n{key}: {val_str}"
        return f"---\n{fm_new}\n---\n" + content[m_fm.end():]

    if sex is not None:
        s_raw = str(sex).strip().lower()
        s_val = "female" if s_raw in ("f", "female", "w", "weiblich") else "male"
        txt = _upsert_fm(txt, "sex", s_val)
        changes.append(f"sex={s_val}")
    if age is not None:
        txt = _upsert_fm(txt, "age", str(int(age)))
        changes.append(f"age={int(age)}")
    if creatine is not None:
        c_bool = str(creatine).strip().lower() in ("true", "yes", "ja", "1", "on")
        txt = _upsert_fm(txt, "creatine", "true" if c_bool else "false")
        cr_row = f"| **Kreatin (`creatine_flag`)** | {'Ja' if c_bool else 'Nein'} | Kalibriert (Stand: {today_iso}) |"
        if re.search(r"(?im)^\|[^\n]*(?:kreatin|creatine)[^\n]*\|$", txt):
            txt = re.sub(r"(?im)^\|[^\n]*(?:kreatin|creatine)[^\n]*\|$", cr_row, txt, count=1)
        changes.append(f"creatine={c_bool}")
    if rhr is not None or hr_max is not None:
        m_hr_row = re.search(r"(?im)^(\|\s*\*\*Max HR / Rest HR\*\*\s*\|\s*)([^|\n]+?)(\s*\|\s*)([^|\n]*?)(\s*\|)$", txt)
        m_hr_skel = re.search(r"(?im)^(\|\s*\*\*Max HR, LTHR & Resting HR\*\*\s*\|\s*)([^|\n]+?)(\s*\|\s*)([^|\n]*?)(\s*\|)$", txt)
        if m_hr_row:
            cur_val = m_hr_row.group(2).strip()
            parts = [p.strip() for p in cur_val.split("/", 1)]
            cur_max = parts[0] if parts else "— bpm"
            cur_rest = parts[1] if len(parts) > 1 else "— bpm"
            new_max = f"{int(hr_max)} bpm" if hr_max is not None else cur_max
            new_rest = f"{int(rhr)} bpm" if rhr is not None else cur_rest
            new_row = f"{m_hr_row.group(1)}{new_max} / {new_rest}{m_hr_row.group(3)}Aktualisiert (Stand: {today_iso}){m_hr_row.group(5)}"
            txt = txt[:m_hr_row.start()] + new_row + txt[m_hr_row.end():]
        elif m_hr_skel:
            cur_val = m_hr_skel.group(2).strip()
            if hr_max is not None:
                cur_val = re.sub(r"(?i)HRmax:\s*[^`·|]+?bpm", f"HRmax: {int(hr_max)} bpm", cur_val, count=1)
            if rhr is not None:
                cur_val = re.sub(r"(?i)RHR:\s*[^`·|]+?bpm", f"RHR: {int(rhr)} bpm", cur_val, count=1)
            new_row = f"{m_hr_skel.group(1)}{cur_val}{m_hr_skel.group(3)}Updated (Stand: {today_iso}){m_hr_skel.group(5)}"
            txt = txt[:m_hr_skel.start()] + new_row + txt[m_hr_skel.end():]
        else:
            if hr_max is not None:
                txt = _upsert_fm(txt, "hr_max", str(int(hr_max)))
            if rhr is not None:
                txt = _upsert_fm(txt, "rhr", str(int(rhr)))
        if hr_max is not None:
            changes.append(f"hr_max={int(hr_max)}")
        if rhr is not None:
            changes.append(f"rhr={int(rhr)}")
    if weight is not None:
        w_f = float(weight)
        if re.search(r"(?im)^\|[^\n]*Biometrie[^\n]*\d+(?:[.,]\d+)?\s*kg", txt):
            txt = re.sub(r"(?im)(^\|[^\n]*Biometrie[^\n]*?)\d+(?:[.,]\d+)?(\s*kg)", rf"\g<1>{w_f:.1f}\2", txt, count=1)
        else:
            txt = _upsert_fm(txt, "weight_kg", f"{w_f:.1f}")
        changes.append(f"weight_kg={w_f:.1f}")
    if kfa is not None:
        k_f = float(kfa)
        if re.search(r"(?im)^\|[^\n]*Biometrie[^\n]*~?\d+(?:[.,–-]\d+)?\s*%\s*KFA", txt):
            txt = re.sub(r"(?im)(^\|[^\n]*Biometrie[^\n]*?)~?\d+(?:[.,–-]\d+)?(\s*%\s*KFA)", rf"\g<1>{k_f:.1f}\2", txt, count=1)
        else:
            txt = _upsert_fm(txt, "kfa_pct", f"{k_f:.1f}")
        changes.append(f"kfa_pct={k_f:.1f}")
    if tau_w_mult is not None:
        tw_f = float(tau_w_mult)
        if not (0.35 <= tw_f <= 2.50):
            sys.exit("coach set-profile: `--tau-w-mult` must be between 0.35 and 2.50")
        txt = _upsert_fm(txt, "tau_w_mult", f"{tw_f:.2f}")
        txt = _upsert_fm(txt, "tau_w_date", today_iso)
        tw_row = f"| **W'-Erholung (`tau_w_mult`)** | {tw_f:.2f}x | Kalibriert (Stand: {today_iso}) |"
        if re.search(r"(?im)^\|[^\n]*(?:tau_w|w'-erholung|w' recovery|reconstitution)[^\n]*\|$", txt):
            txt = re.sub(r"(?im)^\|[^\n]*(?:tau_w|w'-erholung|w' recovery|reconstitution)[^\n]*\|$", tw_row, txt, count=1)
        changes.append(f"tau_w_mult={tw_f:.2f} (date={today_iso})")
    if working_cp is not None:
        wcp_i = int(round(float(working_cp)))
        if not (50 <= wcp_i <= 700):
            sys.exit("coach set-profile: `--working-cp` must be between 50 and 700 W")
        txt = _upsert_fm(txt, "working_cp_w", str(wcp_i))
        txt = _upsert_fm(txt, "working_cp_date", today_iso)
        changes.append(f"working_cp_w={wcp_i}W (date={today_iso})")
    if working_w_prime is not None:
        wwp_f = round(float(working_w_prime), 1)
        if not (2.0 <= wwp_f <= 60.0):
            sys.exit("coach set-profile: `--working-w-prime` must be between 2.0 and 60.0 kJ")
        txt = _upsert_fm(txt, "working_w_prime_kj", f"{wwp_f:.1f}")
        changes.append(f"working_w_prime_kj={wwp_f:.1f}kJ")
    if working_cp_source is not None:
        wsrc = re.sub(r"[^A-Za-z0-9_.\-]", "", str(working_cp_source).strip())
        if wsrc:
            txt = _upsert_fm(txt, "working_cp_source", wsrc)
            changes.append(f"working_cp_source={wsrc}")
    if working_cp_ttl is not None:
        ttl_d = max(1, int(working_cp_ttl))
        exp_iso = (today_d + dt.timedelta(days=ttl_d)).isoformat()
        txt = _upsert_fm(txt, "working_cp_expires", exp_iso)
        changes.append(f"working_cp_expires={exp_iso} ({ttl_d}d)")
    if working_cp_note is not None:
        wnote = str(working_cp_note).strip()
        txt = _upsert_fm(txt, "working_cp_note", _yaml_quote_scalar(wnote))
        changes.append(f"working_cp_note={wnote[:40]}")
    if working_cp is not None or working_w_prime is not None:
        cur_p = coach_engine.parse_athlete_profile(txt)
        wcp_disp = f"{cur_p['working_cp_w']} W" if cur_p.get("working_cp_w") else "— W"
        wwp_disp = f"{cur_p['working_w_prime_kj']:.1f} kJ" if cur_p.get("working_w_prime_kj") is not None else "— kJ"
        wsrc_disp = cur_p.get("working_cp_source") or "manual"
        wexp_disp = f", exp {cur_p['working_cp_expires']}" if cur_p.get("working_cp_expires") else ""
        w_row = f"| **Working CP Anchor** | CP: {wcp_disp} · W': {wwp_disp} | {wsrc_disp} (Stand: {today_iso}{wexp_disp}) |"
        if re.search(r"(?im)^\|[^\n]*Working CP[^\n]*\|$", txt):
            txt = re.sub(r"(?im)^\|[^\n]*Working CP[^\n]*\|$", w_row, txt, count=1)
        elif re.search(r"(?im)^(\|\s*\*\*CP\s*&\s*W'[^\n]*\|)$", txt):
            txt = re.sub(r"(?im)^(\|\s*\*\*CP\s*&\s*W'[^\n]*\|)$", r"\1\n" + w_row, txt, count=1)
    if indoor_cp_offset is not None:
        ioff_i = int(indoor_cp_offset)
        if not (-80 <= ioff_i <= 40):
            sys.exit("coach set-profile: `--indoor-cp-offset` must be between -80 and +40 W")
        txt = _upsert_fm(txt, "indoor_cp_offset_w", str(ioff_i))
        changes.append(f"indoor_cp_offset_w={ioff_i:+d}W")
    if cda_drops is not None:
        cda_f = float(cda_drops)
        if not (0.15 <= cda_f <= 0.60):
            sys.exit("coach set-profile: `--cda-drops` must be between 0.15 and 0.60 m²")
        txt = _upsert_fm(txt, "cda_drops", f"{cda_f:.3f}")
        changes.append(f"cda_drops={cda_f:.3f}")
    if bike_weight is not None:
        bw_f = float(bike_weight)
        if not (4.0 <= bw_f <= 25.0):
            sys.exit("coach set-profile: `--bike-weight` must be between 4.0 and 25.0 kg")
        txt = _upsert_fm(txt, "bike_weight_kg", f"{bw_f:.2f}")
        changes.append(f"bike_weight_kg={bw_f:.2f}kg")
    if auto_accept_field_tests is not None:
        aa_bool = str(auto_accept_field_tests).strip().lower() in ("true", "yes", "ja", "1", "on")
        txt = _upsert_fm(txt, "auto_accept_field_tests", "true" if aa_bool else "false")
        changes.append(f"auto_accept_field_tests={aa_bool}")

    if not changes:
        sys.exit(
            "coach set-profile requires at least one flag: --rhr, --hr-max, --weight, --kfa, --creatine, --age, --sex, "
            "--tau-w-mult, --working-cp, --working-w-prime, --working-cp-source, --working-cp-ttl, --working-cp-note, "
            "--indoor-cp-offset, --cda-drops, --bike-weight, --auto-accept-field-tests"
        )

    txt = re.sub(r"(?m)^Stand:\s*\d{4}-\d{2}-\d{2}\.", f"Stand: {today_iso}.", txt, count=1)
    if execute:
        write(prof_p, txt)
    say(f"coach set-profile ({'applied' if execute else 'dry-run'}): {', '.join(changes)} -> brain/coach/profile.md")
    return changes


def _coach_add_rule(root, brain, hk, text, title=None, execute=False):
    """Atomic token-saving helper to append a dated empirical rule to `brain/coach/playbook.md`."""
    _coach_init(root, brain, hk, execute=execute, quiet=True)
    pb_p = os.path.join(brain, "coach", "playbook.md")
    if not os.path.isfile(pb_p):
        sys.exit("brain/coach/playbook.md not found — run `atlas.py coach context --init --execute` first")
    clean_text = str(text or "").strip()
    if not clean_text:
        sys.exit("coach add-rule requires `--text \"...\"`")
    today_iso = dt.date.today().isoformat()
    bullet = f"- **{title.strip()} (Stand: {today_iso}):** {clean_text}" if (title and str(title).strip()) else f"- **(Stand: {today_iso}):** {clean_text}"
    txt = read(pb_p)
    txt = re.sub(r"(?m)^updated:\s*\d{4}-\d{2}-\d{2}$", f"updated: {today_iso}", txt, count=1)
    txt = re.sub(r"(?m)^Stand:\s*\d{4}-\d{2}-\d{2}\.", f"Stand: {today_iso}.", txt, count=1)
    if not txt.endswith("\n"):
        txt += "\n"
    txt += bullet + "\n"
    if execute:
        write(pb_p, txt)
    say(f"coach add-rule ({'applied' if execute else 'dry-run'}): appended to brain/coach/playbook.md -> {bullet}")
    return bullet


def _coach_compare_epochs(brain, hk, epoch_a, epoch_b):
    """Compare the 7-Pillar Biophysical State Vector across two historical date ranges (`YYYY-MM-DD..YYYY-MM-DD`)."""
    import calendar as _cal_mod

    def _safe_end_date(d_str, fallback_str):
        m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", str(d_str or ""))
        if m:
            y, mo, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if 1 <= mo <= 12:
                last_d = _cal_mod.monthrange(y, mo)[1]
                return dt.date(y, mo, min(day, last_d))
        return dt.date.fromisoformat(fallback_str[:10])

    def _parse_range(spec_s):
        s = str(spec_s or "").strip()
        if ".." in s:
            a, b = s.split("..", 1)
            return a.strip()[:10], b.strip()[:10]
        if re.match(r"^\d{4}-\d{2}$", s):
            y, mo = int(s[:4]), int(s[5:7])
            last_d = _cal_mod.monthrange(y, mo)[1]
            return f"{s}-01", f"{s}-{last_d:02d}"
        return s[:10], s[:10]

    a_lo, a_hi = _parse_range(epoch_a)
    b_lo, b_hi = _parse_range(epoch_b)
    c_state = hk.load_coach_state()
    acts = c_state.get("activities", [])
    prof_p = os.path.join(brain, "coach", "profile.md")
    prof_txt = read(prof_p) if os.path.isfile(prof_p) else ""

    acts_a = [a for a in acts if isinstance(a, dict) and a_lo <= str(a.get("date", ""))[:10] <= a_hi]
    acts_b = [a for a in acts if isinstance(a, dict) and b_lo <= str(a.get("date", ""))[:10] <= b_hi]
    ref_a = _safe_end_date(a_hi, a_lo)
    ref_b = _safe_end_date(b_hi, b_lo)
    bio_store = health_engine.load_biometrics_store(brain)

    tel_a = coach_engine.build_coach_telemetry(prof_txt, acts_a, today=ref_a, biometrics_store=bio_store)
    tel_b = coach_engine.build_coach_telemetry(prof_txt, acts_b, today=ref_b, biometrics_store=bio_store)
    say(f"=== COACH 7-PILLAR EPOCH COMPARISON ({epoch_a} [{len(acts_a)} acts, ref {ref_a}] vs {epoch_b} [{len(acts_b)} acts, ref {ref_b}]) ===")
    say(f"\n--- Epoch A ({epoch_a}) ---\n" + coach_engine.format_seven_pillar_blocks(tel_a, include_actions=False))
    bio_a = health_engine.summarize_biometrics_epoch(bio_store, a_lo, a_hi)
    if bio_a.get("days"):
        say(
            f"  [Biometrics A ({bio_a['days']}d)] RHR={bio_a['avg_rhr'] or '—'} | HRV={bio_a['avg_hrv'] or '—'}ms | "
            f"Sleep={bio_a['avg_sleep_h'] or '—'}h (Deep {bio_a['avg_deep_min'] or '—'}m / REM {bio_a['avg_rem_min'] or '—'}m) | "
            f"Steps={bio_a['avg_steps'] or '—'} | Weight={bio_a['avg_weight_kg'] or '—'}kg"
        )
    say(f"\n--- Epoch B ({epoch_b}) ---\n" + coach_engine.format_seven_pillar_blocks(tel_b, include_actions=False))
    bio_b = health_engine.summarize_biometrics_epoch(bio_store, b_lo, b_hi)
    if bio_b.get("days"):
        say(
            f"  [Biometrics B ({bio_b['days']}d)] RHR={bio_b['avg_rhr'] or '—'} | HRV={bio_b['avg_hrv'] or '—'}ms | "
            f"Sleep={bio_b['avg_sleep_h'] or '—'}h (Deep {bio_b['avg_deep_min'] or '—'}m / REM {bio_b['avg_rem_min'] or '—'}m) | "
            f"Steps={bio_b['avg_steps'] or '—'} | Weight={bio_b['avg_weight_kg'] or '—'}kg"
        )


def _coach_inspect(brain, hk, target, fetch_stream=True):
    """Chat-First deep-dive for a date or Strava ID: full Biometrics+Workout timeline + on-demand 1Hz stream hydration."""
    c_state = hk.load_coach_state()
    acts = list(c_state.get("activities") or [])
    tgt = str(target or "").strip()
    matches = [a for a in acts if str(a.get("date", ""))[:10] == tgt[:10] or str(a.get("id", "")) == tgt]

    # On-demand lazy 1Hz stream hydration for historical (>180d) Strava activities missing local streams
    hydrated = False
    if fetch_stream and matches and c_state.get("strava_connected"):
        stream_cache_dir = os.path.join(brain, "_atlas", "cache", "strava", "streams")
        os.makedirs(stream_cache_dir, exist_ok=True)
        ftp_w, weight_kg = _extract_profile_numbers(brain, hk)
        prof_path = os.path.join(brain, "coach", "profile.md")
        prof_info = coach_engine.parse_athlete_profile(
            read(prof_path) if os.path.isfile(prof_path) else "",
            fallback_ftp=ftp_w,
            fallback_weight=weight_kg,
        )
        eff_cp = float(prof_info.get("cp_w") or ftp_w)
        eff_wp_j = float(prof_info["w_prime_kj"] * 1000.0) if prof_info.get("w_prime_kj") else 20000.0
        for ma in matches:
            aid = str(ma.get("id") or "")
            sp = str(ma.get("sport") or "").lower()
            s_file = os.path.join(stream_cache_dir, f"{aid}.json")
            needs_s = (
                aid.isdigit()
                and sp in ("cycling", "running")
                and int(ma.get("duration_min") or 0) >= 10
                and (not os.path.isfile(s_file) or (sp == "cycling" and ma.get("device_watts") and not ma.get("peaks_fresh")))
            )
            if not needs_s:
                continue
            try:
                env_dict = _load_strava_env(brain)
                token = _strava_refresh_if_needed(brain, env_dict)
                if not token:
                    continue
                import urllib.request
                s_url = (
                    f"https://www.strava.com/api/v3/activities/{aid}/streams"
                    "?keys=watts,heartrate,cadence,velocity_smooth,altitude,temp,time&key_by_type=true"
                )
                req = urllib.request.Request(s_url, headers={"Authorization": f"Bearer {token}"})
                with urllib.request.urlopen(req, timeout=20) as resp:
                    s_raw = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(s_raw, dict):
                    streams = {k: (v.get("data", []) if isinstance(v, dict) else v) for k, v in s_raw.items()}
                    dump_json(s_file, streams)
                    m_calc = _compute_stream_metrics(
                        streams,
                        ftp_watts=ftp_w,
                        weight_kg=weight_kg,
                        sport=sp,
                        cp_watts=eff_cp,
                        w_prime_j=eff_wp_j,
                        device_watts=ma.get("device_watts"),
                        title=str(ma.get("name") or ""),
                        creatine_flag=prof_info.get("creatine_flag"),
                        tau_w_mult=float(prof_info.get("tau_w_mult") or 1.0),
                        hr_max=prof_info.get("hr_max"),
                    )
                    ma.update(m_calc)
                    ma["spike_filter_v"] = int(getattr(pillars_engine, "SPIKE_FILTER_VERSION", 2))
                    hydrated = True
            except Exception:
                pass
        if hydrated:
            dump_json(os.path.join(brain, "coach", "activities.json"), acts)

    bio_store = health_engine.load_biometrics_store(brain)
    eff_date = str(matches[0]["date"])[:10] if (matches and not re.match(r"^\d{4}-\d{2}-\d{2}$", tgt[:10])) else tgt[:10]
    if bio_store.get("days"):
        health_engine.align_activities_with_biometrics(acts, bio_store, brain=brain)
        say(health_engine.format_day_timeline_inspect(eff_date, matches, bio_store))
        say("")
    hyd_note = " (1Hz stream hydrated on-demand)" if hydrated else ""
    say(f"=== COACH ACTIVITY INSPECT ({tgt} | {len(matches)} match(es){hyd_note}) ===")
    for ma in matches:
        say(json.dumps(ma, indent=2, ensure_ascii=False))


def _coach_field_test(root, brain, hk, unit, date_str=None, execute=True, depth_override=None):
    """Schedule a standardized 7-Pillar field test (`1`, `1-std`, `reconst`/`1-pro`, `2`, `2a`, `2b`, `preload`, `lsct`)
    into `calendar/README.md`, automatically adapting Unit 1 to athlete depth (`pro` vs. `standard`) and advising
    Fast Myotypes to split `5m` & `12m` across separate days (`2a` + `2b`)."""
    _coach_init(root, brain, hk, execute=execute, quiet=True)
    d_iso = (date_str or (dt.date.today() + dt.timedelta(days=1)).isoformat())[:10]

    # Resolve athlete depth & Myotype safely (fail-open to `standard`)
    eff_depth = "standard"
    is_fast_myo = False
    z_myo = None
    wp_kj = None
    try:
        ftp_w, weight_kg = _extract_profile_numbers(brain, hk)
        prof_p = os.path.join(brain, "coach", "profile.md")
        prof_txt = read(prof_p) if os.path.isfile(prof_p) else ""
        c_state = hk.load_coach_state()
        tel = coach_engine.build_coach_telemetry(
            prof_txt,
            c_state.get("activities", []),
            fallback_ftp=ftp_w,
            fallback_weight=weight_kg,
            explicit_depth=depth_override if depth_override in ("simple", "standard", "pro") else None,
        )
        eff_depth = str(tel.get("depth") or "standard").lower()
        sp = tel.get("seven_pillars") or {}
        z_myo = (sp.get("pillar4_myotype") or {}).get("myotype_z_score")
        wp_kj = tel.get("effective_w_prime_kj")
        is_fast_myo = bool((z_myo is not None and float(z_myo) > 0.5) or (wp_kj is not None and float(wp_kj) >= 24.0))
    except Exception:
        if depth_override in ("simple", "standard", "pro"):
            eff_depth = depth_override

    unit1_pro = (
        f"- [ ] {d_iso} 17:30 [workout:cycling] Field-Test Unit 1 (Pro): 15s Sprint & 3m/2m/3m W'-Reconstitution (Slope-Mode) "
        f"(65m | 15m WU 55-75%, 1x 15s@200% / 5m@50%, 20m Z1@52%, 1x 3m@135% / 2m@50%, 1x 3m@130% / 10m@50%, 10m CD 60-45%)"
    )
    unit1_std = (
        f"- [ ] {d_iso} 17:30 [workout:cycling] Field-Test Unit 1: 15s Sprint & 3m All-Out Anchor (Slope-Mode) "
        f"(58m | 15m WU 55-75%, 1x 15s@200% / 5m@50%, 20m Z1@52%, 1x 3m@135% / 8m@50%, 10m CD 60-45%)"
    )
    templates = {
        "1": unit1_pro if eff_depth == "pro" else unit1_std,
        "1-std": unit1_std,
        "1-pro": unit1_pro,
        "reconst": unit1_pro,
        "2": f"- [ ] {d_iso} 17:30 [workout:cycling] Field-Test Unit 2: Aerobic Roof & CP Anchor 5m+12m (75m | 15m WU 55-75%, 1x 5m@122% / 32m@52%, 1x 12m@105% / 5m@50%, 6m CD 60-45%)",
        "2a": f"- [ ] {d_iso} 17:30 [workout:cycling] Field-Test Unit 2a: Fresh 12m All-Out CP Anchor (Slope-Mode) (55m | 15m WU 55-75%, 1x 12m@105% / 8m@50%, 20m CD 62-48%)",
        "2b": f"- [ ] {d_iso} 10:30 [workout:cycling] Field-Test Unit 2b: Fresh 5m All-Out VO2max Roof (Slope-Mode) (65m | 15m WU 55-75%, 1x 5m@122% / 10m@50%, 25m Z2@65%, 10m CD 60-45%)",
        "preload": f"- [ ] {d_iso} 10:00 [workout:cycling] Field-Test Unit 3: Durability Preload 25kJ/kg + 5m All-Out (165m | 20m WU 55-72%, 60m Z2@68%, 3x 8m@103% / 4m@55%, 34m Z2@68%, 1x 5m@120% / 10m@50%)",
        "lsct": f"- [ ] {d_iso} 17:30 [workout:cycling] LSCT Submaximal Monitoring + Base (60m | 6m@58%, 6m@78%, 3m@92%, 2m@40%, 35m Z2@68%, 8m CD 60-45%)",
    }
    u_key = str(unit or "1").lower()
    if u_key not in templates:
        sys.exit("coach field-test requires `--unit 1|1-std|reconst|2|2a|2b|preload|lsct`")
    line = templates[u_key]
    cal_path = os.path.join(brain, "calendar", "README.md")
    if execute and os.path.isfile(cal_path):
        with cal_engine.brain_write_lock(brain):
            txt = read(cal_path)
            if "## Timeline" in txt:
                idx_t = txt.index("## Timeline") + len("## Timeline")
                nl = txt.find("\n", idx_t)
                ins_at = nl + 1 if nl >= 0 else len(txt)
                txt = txt[:ins_at] + "\n" + line + "\n" + txt[ins_at:].lstrip("\n")
            else:
                txt = txt.rstrip() + f"\n\n## Timeline\n\n{line}\n"
            write(cal_path, txt)
        _coach_push(root, brain, hk, days=21, execute=True)
    say(f"coach field-test ({'scheduled' if execute else 'dry-run'}, depth={eff_depth}): {line}")
    if u_key == "2" and is_fast_myo:
        say(
            f"  [!] Fast-Myotype Advisory (Z_Myo={z_myo}, W'={wp_kj}kJ): combining 5m + 12m in one session can depress 12m CP by 3-6% due to peripheral SR fatigue. "
            "Prefer `--unit 2a` (fresh 12m) + 48-72h recovery + `--unit 2b` (fresh 5m) when a full test week is available."
        )


def cmd_coach(args):
    root, brain = paths(args)
    hk = hook_module(brain)
    action = getattr(args, "action", None) or "context"
    if getattr(args, "init", False) and action == "context" and not getattr(args, "mode_explicit", False):
        _coach_init(root, brain, hk, execute=args.execute, quiet=False)
        return
    if action == "status":
        _coach_init(root, brain, hk, execute=False, quiet=True)
        c_state = hk.load_coach_state()
        macro = hk.parse_macro_plan()
        conn = coach_connectors.connector_status_summary(brain)
        prof_p = os.path.join(brain, "coach", "profile.md")
        rdy_p = os.path.join(brain, "coach", "readiness.md")
        bio_s = health_engine.load_biometrics_store(brain)
        tel = coach_engine.build_coach_telemetry(
            profile_text=read(prof_p) if os.path.isfile(prof_p) else "",
            activities=c_state.get("activities", []),
            readiness_text=read(rdy_p) if os.path.isfile(rdy_p) else "",
            strava_connected=bool(c_state.get("strava_connected")),
            explicit_depth=getattr(args, "depth", None),
            biometrics_store=bio_s,
        )
        say(f"coach status: module={'coach' in get_state(brain).get('modules', [])}, "
            f"depth={tel['depth']}, readiness={tel['readiness']['status']} ({tel['readiness'].get('flag_4stage')}), "
            f"ctl={tel['pmc']['ctl']:.1f}, tsb={tel['pmc']['tsb']:+.1f}, "
            f"strava_connected={c_state['strava_connected']}, "
            f"google_health_connected={conn['google_health_connected']}, "
            f"hammerhead_connected={conn['hammerhead_connected']}, garmin_connected={conn['garmin_connected']}, "
            f"activities={len(c_state['activities'])}, bio_days={len(bio_s.get('days') or {})}, "
            f"pending_feedback={len(c_state['pending_feedback'])}, "
            f"macro_phase='{macro['active_phase']}', macro_stale={macro['stale']} ({macro['stale_reason']})")
    elif action == "auth-strava":
        _coach_auth_strava(root, brain, args)
    elif action == "auth-google-health":
        _coach_auth_google_health(root, brain, hk, args)
    elif action == "auth-hammerhead":
        _coach_auth_hammerhead(root, brain, hk, args)
    elif action == "auth-garmin":
        _coach_auth_garmin(brain, args)
    elif action == "auth-intervals":
        _coach_auth_intervals(brain, args)
    elif action == "sync":
        eff_days = args.days if getattr(args, "days", None) is not None else 90
        _coach_sync(
            root, brain, hk, days=eff_days, mock_file=args.mock_file,
            wellness_mock=getattr(args, "wellness_mock", None),
            google_health_mock=getattr(args, "google_health_mock", None),
            health_days=getattr(args, "health_days", None),
            backfill_peaks=bool(getattr(args, "backfill_peaks", False)),
            execute=args.execute, quiet=False,
        )
    elif action == "note":
        has_rdy = bool(getattr(args, "sick", False)) or any(getattr(args, k, None) is not None for k in (
            "rhr", "sleep", "sleep_quality", "soreness", "rpe", "hrv", "weight", "leg_pain", "fatigue_7d"
        ))
        has_manual = bool(getattr(args, "log_workout", False) or getattr(args, "sport", None) or getattr(args, "duration", None))
        if not args.text and not has_rdy and not has_manual:
            sys.exit("coach note requires --text \"...\" and/or readiness flags (--rhr, --hrv, --sleep, --soreness, --leg-pain, --rpe, --sick)")
        if args.text and not args.date and not has_rdy and not getattr(args, "activity_id", None):
            sys.exit("coach note requires --date YYYY-MM-DD when logging workout text without readiness flags")
        _coach_note(
            root,
            brain,
            hk,
            date_str=args.date,
            text=args.text,
            rpe=args.rpe,
            rhr=getattr(args, "rhr", None),
            sleep_h=getattr(args, "sleep", None),
            sleep_quality=getattr(args, "sleep_quality", None),
            soreness=getattr(args, "soreness", None),
            hrv_rmssd=getattr(args, "hrv", None),
            weight_kg_in=getattr(args, "weight", None),
            leg_pain=getattr(args, "leg_pain", None),
            fatigue_7d=getattr(args, "fatigue_7d", None),
            activity_id=getattr(args, "activity_id", None),
            log_workout=bool(getattr(args, "log_workout", False)),
            sport=getattr(args, "sport", None),
            duration_min=getattr(args, "duration", None),
            sick=bool(getattr(args, "sick", False)),
        )
    elif action == "zwo":
        _coach_zwo(root, brain, hk, date_str=args.date, days=args.days if args.days is not None else 14)
    elif action in ("push", "fit"):
        _coach_push(
            root, brain, hk, days=args.days if args.days is not None else 14, execute=args.execute,
            mock_dir=getattr(args, "mock_dir", None),
            force_recreate=bool(getattr(args, "recreate", False)),
        )
    elif action == "history":
        c_state = hk.load_coach_state()
        bio_s = health_engine.load_biometrics_store(brain)
        say(coach_engine.query_coach_history(
            c_state.get("activities", []),
            date_from=getattr(args, "from_date", None),
            date_to=getattr(args, "to_date", None),
            months=getattr(args, "months", 6),
            sport_filter=getattr(args, "sport", None),
            search_query=getattr(args, "search", None),
            year=getattr(args, "year", None),
            biometrics_store=bio_s,
            limit=getattr(args, "limit", 80),
        ))
    elif action == "inspect":
        target_d = getattr(args, "date", None) or getattr(args, "deep_dive", None)
        if not target_d:
            sys.exit("coach inspect requires `--date YYYY-MM-DD` (or Strava activity ID)")
        _coach_inspect(brain, hk, target_d, fetch_stream=not bool(getattr(args, "no_stream_fetch", False)))
    elif action == "compare":
        if not (getattr(args, "epoch_a", None) and getattr(args, "epoch_b", None)):
            sys.exit("coach compare requires `--epoch-a YYYY-MM-DD..YYYY-MM-DD --epoch-b YYYY-MM-DD..YYYY-MM-DD`")
        _coach_compare_epochs(brain, hk, args.epoch_a, args.epoch_b)
    elif action == "simulate":
        _coach_simulate(
            brain,
            hk,
            dsl_spec=getattr(args, "dsl", None) or getattr(args, "text", None),
            date_str=getattr(args, "date", None),
            prior_kj=getattr(args, "prior_kj", 0.0) or 0.0,
            prior_sup_kj=getattr(args, "preload_sup_kj", 0.0) or 0.0,
            cho_g_h=getattr(args, "cho_g_h", "60.0"),
            solve_proto=getattr(args, "solve", None),
            form_pct=getattr(args, "form_pct", "0.0"),
            sex=getattr(args, "sex", None),
            alt_m=getattr(args, "alt_m", 0.0) or 0.0,
            temp_c=getattr(args, "temp_c", None),
            heat_accl_days=getattr(args, "heat_accl_days", 0) or 0,
            indoor=bool(getattr(args, "indoor", False)),
            drivetrain_loss=getattr(args, "drivetrain_loss", 0.0) or 0.0,
            cp_override=getattr(args, "cp", None),
            wp_override_kj=getattr(args, "w_prime", None),
            mass_override_kg=getattr(args, "mass_kg", None),
            run_splits=getattr(args, "run_splits", None),
            grade_csv=getattr(args, "grade", None),
            morin_spec=getattr(args, "morin", None),
            re_spec=getattr(args, "re", None),
            tau_w_mult_override=getattr(args, "tau_w_mult", None),
            fit_tau_spec=getattr(args, "fit_tau", None),
        )
    elif action == "set-profile":
        _coach_set_profile(
            root,
            brain,
            hk,
            rhr=getattr(args, "rhr", None),
            hr_max=getattr(args, "hr_max", None),
            weight=getattr(args, "weight", None),
            kfa=getattr(args, "kfa", None),
            creatine=getattr(args, "creatine", None),
            age=getattr(args, "age", None),
            sex=getattr(args, "sex", None),
            tau_w_mult=getattr(args, "tau_w_mult", None),
            working_cp=getattr(args, "working_cp", None),
            working_w_prime=getattr(args, "working_w_prime", None),
            working_cp_source=getattr(args, "working_cp_source", None),
            working_cp_ttl=getattr(args, "working_cp_ttl", None),
            working_cp_note=getattr(args, "working_cp_note", None),
            indoor_cp_offset=getattr(args, "indoor_cp_offset", None),
            cda_drops=getattr(args, "cda_drops", None),
            bike_weight=getattr(args, "bike_weight", None),
            auto_accept_field_tests=getattr(args, "auto_accept_field_tests", None),
            execute=args.execute,
        )
    elif action == "add-rule":
        _coach_add_rule(
            root,
            brain,
            hk,
            text=getattr(args, "text", None),
            title=getattr(args, "title", None),
            execute=args.execute,
        )
    elif action == "field-test":
        _coach_field_test(
            root,
            brain,
            hk,
            unit=getattr(args, "unit", "1"),
            date_str=args.date,
            execute=args.execute,
            depth_override=getattr(args, "depth", None),
        )
    else:
        _coach_context(
            root,
            brain,
            hk,
            mode=args.mode,
            deep_dive=args.deep_dive,
            open_cal=getattr(args, "open", False),
            no_sync=getattr(args, "no_sync", False),
            sync_explicit=bool(getattr(args, "sync", False) or getattr(args, "execute", False)),
            depth_override=getattr(args, "depth", None),
            query_text=getattr(args, "query", None) or "",
        )


