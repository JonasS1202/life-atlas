"""Atlas Adaptive Simple-to-Pro Sports-Science, Physics & Load Engine.

Python 3 standard library only (`math`, `statistics`, `datetime`, `re`, `json`, `os`).
Zero LLM tokens: computes deterministic physiology, biochemistry, biomechanics, and
cross-sport systemic load from 1Hz activity streams, athlete profile, readiness logs,
and calendar constraints.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import statistics
from typing import Any

from . import health_engine
from . import pillars_engine
from .pillars_engine import (  # noqa: F401
    SPIKE_FILTER_VERSION,
    chorley_recovery_taus,
    compute_chorley_w_bal,
    compute_effective_cp_w_prime,
    compute_individual_response_model,
    compute_morin_leg_stiffness,
    compute_running_effectiveness,
    compute_townsend_altitude,
    detect_w_reconstitution_test,
    evaluate_workout_execution,
    expand_spec_to_1hz_watts,
    filter_power_spikes,
    fit_tau_w_mult_from_bouts,
    format_seven_pillar_blocks,
    minetti_running_cost_j_kg_m,
    predict_omnipd_power,
    query_coach_history,
    resolve_individual_tau_w_mult,
    simulate_workout_stream,
    solve_individual_interval_prescriptions,
    solve_running_cs_d_prime,
)

COACH_DURATIONS: tuple[tuple[str, int], ...] = (
    ("5s", 5),
    ("15s", 15),
    ("30s", 30),
    ("1m", 60),
    ("2m", 120),
    ("3m", 180),
    ("5m", 300),
    ("8m", 480),
    ("10m", 600),
    ("12m", 720),
    ("20m", 1200),
    ("30m", 1800),
    ("60m", 3600),
)

DURATION_SECONDS: dict[str, int] = dict(COACH_DURATIONS)

RUN_SPLIT_DISTANCES: tuple[tuple[str, float], ...] = (
    ("1km", 1000.0),
    ("3km", 3000.0),
    ("5km", 5000.0),
    ("10km", 10000.0),
)

DURABILITY_TIERS: tuple[tuple[str, str], ...] = (
    ("15kj_kg", ">15 kJ/kg"),
    ("25kj_kg", ">25 kJ/kg"),
    ("35kj_kg", ">35 kJ/kg"),
    ("5kj_above_cp_kg", ">5 kJ/kg >CP"),
)

PRO_QUERY_RX = re.compile(
    r"(?i)\b(?:cp\b|w['’]|wbal|w['’]?bal|skiba|chorley|omnipd|vlamax|mader|shuttle|glykoly\w*|vo2\s*max|vdot|fatmax|"
    r"ctl\b|atl\b|tsb\b|acwr\b|monoton\w*|trimp\b|rtss\b|hrtss\b|srpe\b|"
    r"typolog\w*|myotyp\w*|z_myo|muskelfaser\w*|fiber\s+type|pdc\b|torque|drehmoment|quadrant\w*|"
    r"durability|erm[uü]dungswiderstand|pw\s*:\s*hr|decoupling|entkopplung|"
    r"ampk|mtor\w*|bosquet|peronnet|hypoxi\w*|rider\s*dna|athlete\s*dna|athleten-?dna|limiter|"
    r"kfa\b|ffm\b|compound\s*score|lsct\b|rmssd\b|hrv\b|red-?s\b|beinfeder\w*|minetti)\b"
)


def format_pace(sec_per_km: float) -> str:
    """Format seconds per km as `M:SS/km`."""
    if not sec_per_km or sec_per_km <= 0 or math.isnan(sec_per_km) or math.isinf(sec_per_km):
        return "—"
    mm = int(sec_per_km // 60)
    ss = int(round(sec_per_km % 60))
    if ss == 60:
        mm += 1
        ss = 0
    return f"{mm}:{ss:02d}/km"


def parse_pace_to_spk(text: str) -> float | None:
    """Parse `4:15/km` or `4:15 min/km` into seconds per kilometer."""
    if not text:
        return None
    m = re.search(r"\b(\d{1,2}):(\d{2})\s*(?:/km|min/km)?\b", str(text), re.I)
    if not m:
        return None
    spk = int(m.group(1)) * 60 + int(m.group(2))
    return float(spk) if 120 <= spk <= 900 else None


def _extract_pace_spk(pinfo: Any) -> tuple[float | None, str | None]:
    """Extract `(sec_per_km, formatted_pace)` from dict, string (`M:SS/km`), or numeric seconds/km."""
    if isinstance(pinfo, dict):
        raw_spk = pinfo.get("sec_per_km")
        spk = float(raw_spk) if raw_spk else parse_pace_to_spk(str(pinfo.get("fmt") or ""))
        if spk and spk > 0:
            return spk, (str(pinfo["fmt"]) if pinfo.get("fmt") else format_pace(spk))
        return None, None
    if isinstance(pinfo, (int, float)) and not isinstance(pinfo, bool):
        spk = float(pinfo)
        return (spk, format_pace(spk)) if spk > 0 else (None, None)
    if isinstance(pinfo, str):
        spk = parse_pace_to_spk(pinfo)
        return (spk, format_pace(spk)) if spk and spk > 0 else (None, None)
    return None, None


def is_valid_cycling_power_activity(a: dict[str, Any] | None) -> bool:
    """Return True ONLY when `sport == 'cycling'` AND `device_watts is not False`.

    Preserves backward compatibility with cached cycling entries that omitted `device_watts`,
    while strictly excluding all running wrist watts (`sport == 'running'`), strength sessions,
    and Strava virtual/estimated non-powermeter rides (`device_watts == False`).
    """
    if not isinstance(a, dict):
        return False
    return str(a.get("sport") or "cycling").strip().lower() == "cycling" and (a.get("device_watts") is not False)


# ---------------------------------------------------------------------------
# 1. Profile Parsing & Adaptive Depth Tiering (`auto | simple | standard | pro`)
# ---------------------------------------------------------------------------

_SKELETON_ANCHOR_KEYS = (
    "height & weight",
    "biometrie",
    "ftp (cycling)",
    "cp & w'",
    "vo2max",
    "max hr",
    "herzfrequenz",
    "running threshold",
    "laufschwelle",
)
_FRONTMATTER_BIO_RX = re.compile(
    r"(?im)^(?:weight_kg|weight|gewicht|kfa_pct|kfa|body_fat_pct|body_fat|age|alter|sex|gender|geschlecht|tau_w_mult)\s*:\s*\S"
)


def is_untouched_skeleton_profile(text: str) -> bool:
    """Return True if profile.md still matches an unedited template with no personal anchors.

    Detects:
      1. Empty/whitespace profiles or raw `{{DATE}}` templates
      2. Unharvested `COACH_DEFAULT_PROFILE` fallback (`— cm · — kg` + default `275 W`)
      3. Neutralized `skeleton/coach/profile.md` table where >= 2 canonical anchor rows exist
         and NONE contain numeric measurements (all still `—` placeholders) and no frontmatter
         biometrics (`weight_kg`, `age`, `sex`, `kfa_pct`, `tau_w_mult`) are filled in.

    A partial edit (e.g., filling in only Weight or FTP) immediately returns `False`, and because
    all remaining skeleton rows use `—` placeholders instead of synthetic defaults, untouched rows
    never leak fake biometrics into telemetry.
    """
    if not text or not text.strip():
        return True
    if "Stand: {{DATE}}" in text:
        return True
    # Unharvested COACH_DEFAULT_PROFILE fallback
    if "| **Biometrie** | — cm · — kg |" in text and "| **FTP (Cycling)** | 275 W |" in text:
        return True

    # If user filled any personal biometric key in YAML frontmatter / key-value lines, it's edited
    if _FRONTMATTER_BIO_RX.search(text):
        return False

    anchor_rows = 0
    populated_anchors = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if "|" not in line:
            continue
        cells = [c.strip().strip("`*") for c in line.strip("|").split("|")]
        if len(cells) < 2:
            continue
        k_low = cells[0].lower()
        if any(ak in k_low for ak in _SKELETON_ANCHOR_KEYS):
            anchor_rows += 1
            if re.search(r"(?<![A-Za-z])\d", cells[1]):
                populated_anchors += 1

    return anchor_rows >= 2 and populated_anchors == 0


def parse_athlete_profile(profile_text: str, fallback_ftp: int | None = None, fallback_weight: float | None = None) -> dict[str, Any]:
    """Parse `brain/coach/profile.md` frontmatter and biometrics/thresholds table."""
    explicit_fields: set[str] = set()
    info: dict[str, Any] = {
        "depth": "auto",
        "is_skeleton": is_untouched_skeleton_profile(profile_text),
        "has_casual_intent": bool(
            profile_text
            and re.search(
                r"(?i)(?:nothing\s+fancy|casual|just\s+(?:let\s+me\s+)?(?:go\s+)?run|ohne\s+(?:leistungsdruck|schnickschnack)|einfach\s+\d+\s*x)",
                profile_text,
            )
        ),
        "weight_kg": fallback_weight,
        "height_cm": None,
        "kfa_pct": None,
        "age": None,
        "sex": "neutral",
        "creatine_flag": None,
        "bike_weight_kg": None,
        "cda_drops": None,
        "indoor_cp_offset_w": None,
        "power_sensor": None,
        "coach_style": "direct-demanding",
        "accountability": "strict",
        "ftp_w": fallback_ftp,
        "has_explicit_ftp": False,
        "cp_w": None,
        "w_prime_kj": None,
        "tau_w_mult": None,
        "tau_w_date": None,
        "cs_mps": None,
        "d_prime_m": None,
        "lt2_pace_spk": None,
        "hr_max": None,
        "rhr": None,
        "lthr": None,
        "vo2max": None,
        "fueling_g_h": None,
        "primary_sport": "",
        "weekly_budget": "",
        "schedule": "",
        "bio_rules": [],
        "explicit_fields": [],
    }
    if not profile_text:
        if info["weight_kg"] is None:
            info["weight_kg"] = 67.0
        return info

    def _parse_kfa_from_str(s: str) -> float | None:
        m_rng = re.search(r"(\d{1,2}(?:[.,]\d+)?)\s*[–—-]\s*(\d{1,2}(?:[.,]\d+)?)\s*%\s*(?:kfa|body\s*fat|körperfett)?", s, re.I)
        if m_rng and any(t in s.lower() for t in ("kfa", "body fat", "körperfett", "fat")):
            a = float(m_rng.group(1).replace(",", "."))
            b = float(m_rng.group(2).replace(",", "."))
            return round(0.5 * (a + b), 1)
        m_single = re.search(r"(\d{1,2}(?:[.,]\d+)?)\s*%\s*(?:kfa|body\s*fat|körperfett)\b", s, re.I)
        if not m_single and any(t in s.lower() for t in ("kfa", "body fat", "körperfett")):
            m_single = re.search(r"(\d{1,2}(?:[.,]\d+)?)\s*%", s)
        if m_single:
            return round(float(m_single.group(1).replace(",", ".")), 1)
        return None

    # Parse YAML frontmatter & standalone `key: val` lines
    fm_scan = profile_text
    if profile_text.startswith("---"):
        end = profile_text.find("\n---", 3)
        if end > 0:
            fm_scan = profile_text[3:end]
    m_dep = re.search(r"(?im)^depth\s*:\s*([a-z]+)\b", fm_scan)
    if m_dep and m_dep.group(1).lower() in ("auto", "simple", "standard", "pro"):
        info["depth"] = m_dep.group(1).lower()
    m_sex = re.search(r"(?im)^(?:sex|gender|geschlecht)\s*:\s*([a-zäöü]+)\b", profile_text)
    if m_sex:
        sx = m_sex.group(1).lower()
        if sx in ("m", "male", "mann", "männlich"):
            info["sex"] = "male"
            explicit_fields.add("sex")
        elif sx in ("f", "w", "female", "frau", "weiblich"):
            info["sex"] = "female"
            explicit_fields.add("sex")
    m_age_fm = re.search(r"(?im)^(?:age|alter)\s*:\s*(\d{2})\b", profile_text)
    if m_age_fm:
        info["age"] = int(m_age_fm.group(1))
        explicit_fields.add("age")
    m_wt_kv = re.search(r"(?im)^(?:weight_kg|weight|gewicht)\s*:\s*(\d{2,3}(?:[.,]\d+)?)\b", profile_text)
    if m_wt_kv:
        info["weight_kg"] = float(m_wt_kv.group(1).replace(",", "."))
        explicit_fields.add("weight_kg")
    m_kfa_kv = re.search(r"(?im)^(?:kfa_pct|kfa|body_fat_pct|body_fat)\s*:\s*(\d{1,2}(?:[.,]\d+)?)\b", profile_text)
    if m_kfa_kv:
        info["kfa_pct"] = float(m_kfa_kv.group(1).replace(",", "."))
        explicit_fields.add("kfa_pct")
    m_cr_kv = re.search(r"(?im)^(?:creatine|creatine_flag|kreatin)\s*:\s*(true|false|yes|no|ja|nein|1|0)\b", profile_text)
    if m_cr_kv:
        info["creatine_flag"] = m_cr_kv.group(1).lower() in ("true", "yes", "ja", "1")
        explicit_fields.add("creatine_flag")
    m_style = re.search(r"(?im)^coach_style\s*:\s*([a-z0-9_-]+)\b", profile_text)
    if m_style:
        info["coach_style"] = m_style.group(1).lower()
    m_acc = re.search(r"(?im)^accountability\s*:\s*([a-z0-9_-]+)\b", profile_text)
    if m_acc:
        info["accountability"] = m_acc.group(1).lower()
    m_tw = re.search(r"(?im)^tau_w_mult\s*:\s*(\d+(?:[.,]\d+)?)\s*x?\b", profile_text)
    if m_tw:
        try:
            tw_v = float(m_tw.group(1).replace(",", "."))
            if 0.35 <= tw_v <= 2.50:
                info["tau_w_mult"] = round(tw_v, 2)
                explicit_fields.add("tau_w_mult")
        except ValueError:
            pass
    m_twd = re.search(r"(?im)^tau_w_date\s*:\s*(\d{4}-\d{2}-\d{2})\b", profile_text)
    if m_twd:
        info["tau_w_date"] = m_twd.group(1)

    in_rules = False
    for raw_line in profile_text.splitlines():
        line = raw_line.strip()
        low = line.lower()

        if line.startswith("## "):
            in_rules = any(k in low for k in ("bio-rules", "bio-feedback", "learned", "regeln", "personal"))
            continue
        if in_rules and line.startswith(("- ", "* ")) and "<!--" not in line:
            info["bio_rules"].append(line[2:].strip())

        if not any(sw in low for sw in ("schlaf", "sleep")):
            if any(
                kw in low
                for kw in (
                    "weekday window",
                    "training window",
                    "primary window",
                    "window",
                    "schedule",
                    "trainingsfenster",
                    "zeitfenster",
                    "mo–fr",
                    "mo-fr",
                    "mon–fri",
                    "mon-fri",
                    "werktags",
                )
            ):
                m_sch = re.search(r"(\d{1,2}:\d{2}\s*[–—-]\s*\d{1,2}:\d{2})", line)
                if m_sch and not info["schedule"]:
                    info["schedule"] = m_sch.group(1)

        if "|" not in line:
            if line.startswith(("- ", "* ")):
                m_w_b = re.search(r"(?i)\b(?:weight|gewicht)\b[^0-9]*(\d{2,3}(?:[.,]\d+)?)\s*kg\b", line)
                if m_w_b:
                    info["weight_kg"] = float(m_w_b.group(1).replace(",", "."))
                    explicit_fields.add("weight_kg")
                kfa_b = _parse_kfa_from_str(line)
                if kfa_b is not None:
                    info["kfa_pct"] = kfa_b
                    explicit_fields.add("kfa_pct")
            if not info["primary_sport"]:
                if any(w in low for w in ("laufen", "running", "joggen")) and not any(w in low for w in ("cycling", "rennrad", "rad")):
                    info["primary_sport"] = "running"
            continue

        cells = [c.strip().strip("`*") for c in line.strip("|").split("|")]
        if len(cells) < 2:
            continue
        k_low = cells[0].lower()
        v_raw = cells[1]
        v_low = v_raw.lower()
        full_row = " ".join(cells)

        if "radgewicht" in k_low or "bike weight" in k_low or "m_bike" in k_low or "systemgewicht" in k_low:
            m_bk = re.search(r"(?<![0-9.,])(\d{1,2}(?:[.,]\d+)?)\s*kg\b", v_low)
            if m_bk:
                info["bike_weight_kg"] = float(m_bk.group(1).replace(",", "."))
                explicit_fields.add("bike_weight_kg")

        elif any(w in k_low for w in ("biometrie", "height", "weight", "körpermaße", "gewicht", "kfa", "body fat", "körperfett")):
            m_cm = re.search(r"(?<![0-9.,])(\d{3})\s*cm\b", v_low)
            if m_cm:
                info["height_cm"] = int(m_cm.group(1))
                explicit_fields.add("height_cm")
            m_kg = re.search(r"(?<![0-9.,])(\d{2,3}(?:[.,]\d+)?)\s*kg\b", v_low)
            if m_kg:
                info["weight_kg"] = float(m_kg.group(1).replace(",", "."))
                explicit_fields.add("weight_kg")
            kfa_cand = _parse_kfa_from_str(full_row)
            if kfa_cand is not None:
                info["kfa_pct"] = kfa_cand
                explicit_fields.add("kfa_pct")
            m_age = re.search(r"(\d{2})\s*(?:y|yo|jahre|j\.)\b", full_row.lower())
            if m_age and not info["age"]:
                info["age"] = int(m_age.group(1))
                explicit_fields.add("age")
            if any(w in full_row.lower() for w in ("male", "männlich")) and "female" not in full_row.lower():
                info["sex"] = "male"
                explicit_fields.add("sex")
            elif any(w in full_row.lower() for w in ("female", "weiblich")):
                info["sex"] = "female"
                explicit_fields.add("sex")

        elif "kreatin" in k_low or "creatine" in k_low:
            if any(w in v_low for w in ("ja", "yes", "true", "5g", "5 g", "aktiv", "daily", "täglich")):
                info["creatine_flag"] = True
                explicit_fields.add("creatine_flag")
            elif any(w in v_low for w in ("nein", "no", "false", "kein", "none")):
                info["creatine_flag"] = False
                explicit_fields.add("creatine_flag")

        elif "cda" in k_low:
            m_cda = re.search(r"(0[.,]\d{2,4})\b", v_low)
            if m_cda:
                info["cda_drops"] = float(m_cda.group(1).replace(",", "."))
                explicit_fields.add("cda_drops")

        elif "indoor" in k_low and "offset" in k_low:
            m_off = re.search(r"([+-]?\d{1,2})\s*w\b", v_low)
            if m_off:
                info["indoor_cp_offset_w"] = int(m_off.group(1))
                explicit_fields.add("indoor_cp_offset_w")

        elif "tau_w" in k_low or "w'-erholung" in k_low or "w' recovery" in k_low or "reconstitution" in k_low:
            m_tw_t = re.search(r"(\d+(?:[.,]\d+)?)\s*x?\b", v_low)
            if m_tw_t:
                try:
                    tw_v = float(m_tw_t.group(1).replace(",", "."))
                    if 0.35 <= tw_v <= 2.50:
                        info["tau_w_mult"] = round(tw_v, 2)
                        explicit_fields.add("tau_w_mult")
                except ValueError:
                    pass
            m_td_t = re.search(r"(\d{4}-\d{2}-\d{2})", full_row)
            if m_td_t and not info.get("tau_w_date"):
                info["tau_w_date"] = m_td_t.group(1)

        elif "coach" in k_low and ("stil" in k_low or "style" in k_low or "persona" in k_low or "ton" in k_low):
            if any(w in v_low for w in ("world-tour", "direkt", "direct", "strict", "fordernd", "hart")):
                info["coach_style"] = "direct-demanding"
                info["accountability"] = "strict"
            elif any(w in v_low for w in ("sanft", "gentle", "supportive", "calm", "empathisch")):
                info["coach_style"] = "supportive"
                info["accountability"] = "gentle"
            else:
                info["coach_style"] = "analytical"
                info["accountability"] = "balanced"

        elif "primary" in k_low or "hauptsport" in k_low or "sportart" in k_low:
            info["primary_sport"] = re.sub(r"[`*]", "", v_raw).strip()

        elif "weekly time" in k_low or "volumen" in k_low or "umfang" in k_low or "zeitbudget" in k_low:
            info["weekly_budget"] = re.sub(r"[`*]", "", v_raw).strip()

        elif "ftp" in k_low and "cp" not in k_low:
            m_w = re.search(r"(\d{2,3})\s*w\b", v_low)
            if m_w:
                info["ftp_w"] = int(m_w.group(1))
                if not info["is_skeleton"]:
                    info["has_explicit_ftp"] = True
                    explicit_fields.add("ftp_w")

        elif "cp" in k_low and ("w'" in k_low or "critical power" in k_low or "critical" in v_low):
            m_cp = re.search(r"(?:cp\s*[:=]?\s*)?(\d{2,3})\s*w\b", v_low)
            if m_cp:
                info["cp_w"] = int(m_cp.group(1))
                explicit_fields.add("cp_w")
            m_wp = re.search(r"(\d{1,2}(?:[.,]\d+)?)\s*kj\b", v_low)
            if m_wp:
                info["w_prime_kj"] = float(m_wp.group(1).replace(",", "."))

        elif "cs" in k_low or "running threshold" in k_low or "laufschwelle" in k_low:
            spk = parse_pace_to_spk(v_raw)
            if spk:
                info["lt2_pace_spk"] = spk
                info["cs_mps"] = round(1000.0 / spk, 3)
            m_dp = re.search(r"(\d{2,3}(?:[.,]\d+)?)\s*m\b", v_low)
            if m_dp and ("d'" in k_low or "d'" in v_low or "d:" in v_low):
                info["d_prime_m"] = float(m_dp.group(1).replace(",", "."))
            m_lthr = re.search(r"lthr\s*[:=]?\s*(\d{2,3})\s*bpm", v_low)
            if m_lthr:
                info["lthr"] = int(m_lthr.group(1))

        elif "max hr" in k_low or "herzfrequenz" in k_low or "ruhepuls" in k_low or "resting hr" in k_low:
            m_max = re.search(r"(?:hrmax|max\s*hr|max)\s*[:=]?\s*~?(\d{3})\s*bpm", v_low)
            if not m_max:
                m_max = re.search(r"\b(1[5-9]\d|2[0-2]\d)\s*bpm\b", v_low)
            if m_max:
                info["hr_max"] = int(m_max.group(1))
                explicit_fields.add("hr_max")
            m_rhr = re.search(r"(?:rhr|rest(?:ing)?\s*hr|ruhepuls)\s*[:=]?\s*~?(\d{2})\s*bpm", v_low)
            if not m_rhr:
                # Also match `~200 bpm / 48 bpm` slash format
                m_slash = re.search(r"/\s*~?([3-8]\d)\s*bpm", v_low)
                if m_slash:
                    m_rhr = m_slash
            if m_rhr:
                info["rhr"] = int(m_rhr.group(1))
                explicit_fields.add("rhr")
            m_lthr = re.search(r"lthr\s*[:=]?\s*~?(\d{2,3})\s*bpm", v_low)
            if m_lthr:
                info["lthr"] = int(m_lthr.group(1))

        elif "lthr" in k_low:
            m_lthr = re.search(r"(\d{2,3})\s*bpm", v_low)
            if m_lthr:
                info["lthr"] = int(m_lthr.group(1))

        elif "vo2max" in k_low or "vo₂max" in k_low:
            m_vo2 = re.search(r"(\d{2}(?:[.,]\d+)?)\s*ml", v_low)
            if m_vo2 and not info["is_skeleton"]:
                info["vo2max"] = float(m_vo2.group(1).replace(",", "."))

        elif "fueling" in k_low or "kohlenhydrat" in k_low or "verpflegung" in k_low:
            m_f = re.search(r"(\d{2,3})\s*g\s*/\s*h", v_low)
            if m_f:
                info["fueling_g_h"] = int(m_f.group(1))

        elif any(w in k_low for w in ("window", "schedule", "trainingsfenster", "zeitfenster")) and "schlaf" not in k_low and "sleep" not in k_low:
            m_sch = re.search(r"(\d{1,2}:\d{2}\s*[–—-]\s*\d{1,2}:\d{2})", v_raw)
            if m_sch:
                info["schedule"] = m_sch.group(1)
            elif not info["schedule"]:
                info["schedule"] = re.sub(r"[`*]", "", v_raw).strip()

    info["explicit_fields"] = sorted(explicit_fields)
    if info["weight_kg"] is None:
        info["weight_kg"] = 67.0
    return info


def resolve_coach_depth(
    explicit_depth: str | None = None,
    profile_info: dict[str, Any] | None = None,
    activities: list[dict[str, Any]] | None = None,
    readiness_rows: list[dict[str, Any]] | None = None,
    strava_connected: bool = False,
    query_text: str = "",
) -> str:
    """Resolve active coaching tier: `simple | standard | pro`."""
    if explicit_depth and explicit_depth.lower() in ("simple", "standard", "pro"):
        return explicit_depth.lower()
    prof = profile_info or {}
    p_depth = str(prof.get("depth") or "auto").lower()
    if p_depth in ("simple", "standard", "pro"):
        return p_depth

    # `auto` heuristic:
    if query_text and PRO_QUERY_RX.search(query_text):
        return "pro"

    acts = activities or []
    has_power_streams = any(
        is_valid_cycling_power_activity(a)
        and bool(a.get("peaks_fresh") or a.get("np_w") or a.get("w_bal_min_pct") is not None)
        for a in acts
    )
    has_pace_streams = sum(1 for a in acts if isinstance(a, dict) and a.get("best_paces")) >= 1
    has_readiness = bool(readiness_rows)

    if has_power_streams or prof.get("cp_w") or prof.get("w_prime_kj") or has_readiness:
        return "pro"
    if prof.get("has_explicit_ftp") and (acts or strava_connected):
        return "pro"
    if prof.get("has_casual_intent") and not prof.get("has_explicit_ftp") and not prof.get("lt2_pace_spk"):
        return "simple"
    if has_pace_streams:
        return "pro"

    # Check if user has structured thresholds/Strava basics or untouched coach module onboarding -> `standard`
    if prof.get("has_explicit_ftp") or prof.get("lt2_pace_spk") or prof.get("lthr") or strava_connected:
        return "standard"
    if prof.get("is_skeleton") and not prof.get("has_casual_intent"):
        return "standard"

    # Default for casual fitness / no thresholds / "just run 2x/week" -> `simple`
    return "simple"


# ---------------------------------------------------------------------------
# 2. Power-Duration (`CP/W'`), Running (`CS/D'`), Skiba `W'bal`, Typology & Torque
# ---------------------------------------------------------------------------

def mmp_from_watts(watts: list[float], durations: tuple[tuple[str, int], ...] = COACH_DURATIONS) -> dict[str, int]:
    """Compute Mean Maximal Power dict in O(N) using prefix sums."""
    n = len(watts)
    if not n:
        return {}
    pref = [0.0] * (n + 1)
    for i, w in enumerate(watts):
        pref[i + 1] = pref[i] + max(0.0, float(w or 0.0))
    peaks: dict[str, int] = {}
    for label, sec in durations:
        if n < sec:
            continue
        best = 0.0
        for i in range(n - sec + 1):
            avg = (pref[i + sec] - pref[i]) / sec
            if avg > best:
                best = avg
        if best > 0:
            peaks[label] = int(round(best))
    return peaks


def _ols_linear(xs: list[float], ys: list[float]) -> tuple[float, float, float]:
    """Return `(slope, intercept, r2)` for ordinary least squares `y = slope * x + intercept`."""
    n = len(xs)
    if n < 2:
        return 0.0, 0.0, 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 1e-12:
        return 0.0, my, 0.0
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    slope = sxy / sxx
    intercept = my - slope * mx
    sst = sum((y - my) ** 2 for y in ys)
    if sst <= 1e-12:
        return slope, intercept, 0.0
    sse = sum((y - (slope * x + intercept)) ** 2 for x, y in zip(xs, ys))
    r2 = max(0.0, min(1.0, 1.0 - (sse / sst)))
    return slope, intercept, r2


def solve_cp_w_prime(mmp_dict: dict[str, int | float]) -> dict[str, Any]:
    """2-parameter Monod & Scherrer linear Work-Time `CP/W'` solver (`W(t) = CP * t + W'`) over 3m–20m MMPs.

    Quality gating:
      - >= 1 short anchor in [180s, 300s) (i.e. < 5m, such as 3m)
      - >= 1 long anchor in [720s, 1200s] (i.e. >= 12m, such as 12m or 20m)
      - R^2 >= 0.98
      - Physiological monotonicity: P_short > P_long * 1.05 and W' >= 2.0 kJ
    """
    points: list[tuple[int, float, str]] = []
    for lbl, val in (mmp_dict or {}).items():
        if not val or val <= 0:
            continue
        sec = DURATION_SECONDS.get(str(lbl))
        if sec is None and str(lbl).isdigit():
            sec = int(lbl)
        if sec is not None and 180 <= sec <= 1200:
            points.append((sec, float(val), str(lbl)))
    points.sort(key=lambda x: x[0])

    has_short = any(180 <= s < 300 for s, _, _ in points)
    has_long = any(720 <= s <= 1200 for s, _, _ in points)
    if len(points) < 2:
        return {
            "valid": False,
            "cp_w": None,
            "w_prime_j": None,
            "w_prime_kj": None,
            "r2": 0.0,
            "anchors": [p[2] for p in points],
            "quality_flag": "insufficient anchors in 3m–20m window (need >=1 <5m and >=1 >=12m)",
        }

    ts = [float(p[0]) for p in points]
    works = [float(p[0]) * p[1] for p in points]
    cp, w_prime, r2 = _ols_linear(ts, works)

    p_short = points[0][1]
    p_long = points[-1][1]
    reasons: list[str] = []
    if not has_short:
        reasons.append("missing <5m maximal anchor (e.g. 3m)")
    if not has_long:
        reasons.append("missing >=12m maximal anchor (e.g. 12m/20m)")
    if r2 < 0.98:
        reasons.append(f"R^2={r2:.3f} < 0.98 (uneven effort across durations)")
    if cp <= 50 or w_prime < 2000.0 or p_short <= p_long * 1.05:
        reasons.append("non-maximal flat curve (need true all-out short & long efforts)")
    if w_prime > 55000.0 or (p_long > 0 and cp < 0.62 * p_long):
        reasons.append("unpaced submaximal long anchor skewed 2-parameter slope (W' > 55 kJ or CP << P_long)")

    valid = len(reasons) == 0
    return {
        "valid": valid,
        "cp_w": int(round(cp)) if cp > 0 else None,
        "w_prime_j": int(round(w_prime)) if w_prime > 0 else None,
        "w_prime_kj": round(w_prime / 1000.0, 1) if w_prime > 0 else None,
        "r2": round(r2, 4),
        "anchors": [p[2] for p in points],
        "quality_flag": "OK" if valid else "; ".join(reasons),
    }


def solve_cs_d_prime(best_paces: dict[str, Any]) -> dict[str, Any]:
    """2-parameter Running Critical Speed (`d(t) = CS * t + D'`) solver from split records (1km–10km)."""
    dist_map = dict(RUN_SPLIT_DISTANCES)
    points: list[tuple[float, float, str]] = []
    for lbl, val in (best_paces or {}).items():
        dist_m = dist_map.get(lbl)
        if not dist_m:
            continue
        spk, _fmt = _extract_pace_spk(val)
        if spk and spk > 0:
            t_sec = spk * (dist_m / 1000.0)
            if 130.0 <= t_sec <= 3600.0:
                points.append((t_sec, dist_m, lbl))

    points.sort(key=lambda x: x[0])
    # Prefer anchors in 2.5m..30m (1km, 3km, 5km); include 10km when needed for >=2 anchors (e.g. 5km + 10km)
    core_pts = [p for p in points if p[0] <= 1800.0]
    if len(core_pts) >= 2:
        points = core_pts

    if len(points) < 2:
        return {
            "valid": False,
            "cs_mps": None,
            "cs_pace_spk": None,
            "cs_pace_fmt": "—",
            "d_prime_m": None,
            "r2": 0.0,
            "anchors": [p[2] for p in points],
            "quality_flag": "need >=2 running split anchors (e.g. 1km/3km + 5km, or 5km + 10km)",
        }

    has_short = any(t <= 1650.0 for t, _, _ in points)
    has_long = any(t >= 720.0 for t, _, _ in points)
    has_spread = points[-1][0] >= points[0][0] * 1.45
    ts = [p[0] for p in points]
    ds = [p[1] for p in points]
    cs_mps, d_prime_m, r2 = _ols_linear(ts, ds)

    v_short = points[0][1] / points[0][0]
    v_long = points[-1][1] / points[-1][0]
    reasons: list[str] = []
    if not has_short:
        reasons.append("missing short running anchor (1km/3km/5km)")
    if not has_long:
        reasons.append("missing >=12m running anchor (5km/10km)")
    if not has_spread:
        reasons.append("insufficient duration spread across running splits")
    if r2 < 0.98:
        reasons.append(f"R^2={r2:.3f} < 0.98")
    if cs_mps <= 1.5 or d_prime_m < 20.0 or v_short <= v_long * 1.02:
        reasons.append("non-maximal pace progression across distances")

    valid = len(reasons) == 0
    spk_cs = (1000.0 / cs_mps) if cs_mps > 0.5 else None
    return {
        "valid": valid,
        "cs_mps": round(cs_mps, 3) if cs_mps > 0 else None,
        "cs_pace_spk": round(spk_cs, 1) if spk_cs else None,
        "cs_pace_fmt": format_pace(spk_cs) if spk_cs else "—",
        "d_prime_m": int(round(d_prime_m)) if d_prime_m > 0 else None,
        "r2": round(r2, 4),
        "anchors": [p[2] for p in points],
        "quality_flag": "OK" if valid else "; ".join(reasons),
    }


def compute_skiba_w_bal(
    watts: list[float],
    cp_watts: float,
    w_prime_j: float = 20000.0,
    dt_s: float = 1.0,
) -> dict[str, Any]:
    """1Hz Skiba differential `W'bal` ODE (Skiba et al. 2012, 2015).

    For P_t > CP:  W'_bal(t) = max(0, W'_bal(t-1) - (P_t - CP) * dt)
    For P_t <= CP: tau_W' = 546 * exp(-0.01 * (CP - P_t)) + 316
                   W'_bal(t) = W' - (W' - W'_bal(t-1)) * exp(-dt / tau_W')
    """
    if not watts or cp_watts <= 0 or w_prime_j <= 0:
        return {"w_bal_min_pct": None, "w_bal_min_j": None, "matches_burned": 0, "kj_above_cp": 0.0}

    w_bal = float(w_prime_j)
    min_w_bal = w_bal
    total_above_j = 0.0

    # Match detection: a match is counted once per supra-CP bout / deep depletion cycle
    # when either continuous supra-CP work >= 2000 J (>2 kJ) OR W'bal drops < 50% W'.
    matches = 0
    bout_above_j = 0.0
    sub_cp_streak_s = 0.0
    bout_counted = False
    deep_armed = True

    for raw_p in watts:
        p = max(0.0, float(raw_p or 0.0))
        if p > cp_watts:
            burn = (p - cp_watts) * dt_s
            total_above_j += burn
            bout_above_j += burn
            sub_cp_streak_s = 0.0
            w_bal = max(0.0, w_bal - burn)
            if w_bal < min_w_bal:
                min_w_bal = w_bal

            if not bout_counted and (bout_above_j >= 2000.0 or (deep_armed and w_bal < 0.50 * w_prime_j)):
                matches += 1
                bout_counted = True
                if w_bal < 0.50 * w_prime_j:
                    deep_armed = False
        else:
            d_cp = cp_watts - p
            tau = 546.0 * math.exp(-0.01 * d_cp) + 316.0
            w_bal = w_prime_j - (w_prime_j - w_bal) * math.exp(-dt_s / tau)
            sub_cp_streak_s += dt_s
            # End continuous supra-CP bout after >10s below CP
            if sub_cp_streak_s >= 10.0:
                bout_above_j = 0.0
                bout_counted = False
            if w_bal >= 0.65 * w_prime_j:
                deep_armed = True

    return {
        "w_bal_min_pct": round((min_w_bal / w_prime_j) * 100.0, 1),
        "w_bal_min_j": int(round(min_w_bal)),
        "matches_burned": matches,
        "kj_above_cp": round(total_above_j / 1000.0, 1),
    }


def estimate_fiber_typology(mmp_dict: dict[str, int | float], cp_watts: float) -> dict[str, Any]:
    """Muscle Fiber Typology proxy from `P5s/CP`, `P15s/CP`, and log-log PDC decay exponent `b` (`P(t) = a * t^-b`)."""
    if not mmp_dict or not cp_watts or cp_watts <= 0:
        return {"typology": "Unknown", "p5s_cp": None, "p15s_cp": None, "pdc_b": None, "hint": ""}

    p5 = float(mmp_dict.get("5s") or 0.0)
    p15 = float(mmp_dict.get("15s") or 0.0)
    p5s_cp = round(p5 / cp_watts, 2) if p5 > 0 else None
    p15s_cp = round(p15 / cp_watts, 2) if p15 > 0 else None

    # Log-log regression across 15s..20m: ln(P) = ln(a) - b * ln(t)
    xs_ln: list[float] = []
    ys_ln: list[float] = []
    for lbl, sec in COACH_DURATIONS:
        if 15 <= sec <= 1200 and mmp_dict.get(lbl) and float(mmp_dict[lbl]) > 0:
            xs_ln.append(math.log(float(sec)))
            ys_ln.append(math.log(float(mmp_dict[lbl])))

    pdc_b = None
    if len(xs_ln) >= 3:
        slope, _inter, _r2 = _ols_linear(xs_ln, ys_ln)
        pdc_b = round(max(0.0, -slope), 3)

    if p5s_cp is None and p15s_cp is None and pdc_b is None:
        return {"typology": "Unknown", "p5s_cp": None, "p15s_cp": None, "pdc_b": None, "hint": ""}

    # Score typology signals (-1 Slow, 0 Balanced, +1 Fast)
    fast_votes = 0
    slow_votes = 0
    if p5s_cp is not None:
        if p5s_cp >= 3.60:
            fast_votes += 2
        elif p5s_cp <= 2.85:
            slow_votes += 2
    if p15s_cp is not None:
        if p15s_cp >= 3.10:
            fast_votes += 1
        elif p15s_cp <= 2.45:
            slow_votes += 1
    if pdc_b is not None:
        if pdc_b >= 0.16:
            fast_votes += 2
        elif pdc_b <= 0.10:
            slow_votes += 2

    if fast_votes > slow_votes and fast_votes >= 2:
        typ = "Fast"
        hint = "Type II bias: high anaerobic reserve; allow >=48h recovery after HIIT, moderate volume, higher F_opt cadence."
    elif slow_votes > fast_votes and slow_votes >= 2:
        typ = "Slow"
        hint = "Type I diesel bias: high fractional utilization & fatigue resistance; responds well to threshold density & volume."
    else:
        typ = "Balanced"
        hint = "Balanced Type I/IIa profile: responds well to polarized/pyramidal distribution and standard 24–48h HIIT spacing."

    return {
        "typology": typ,
        "p5s_cp": p5s_cp,
        "p15s_cp": p15s_cp,
        "pdc_b": pdc_b,
        "hint": hint,
    }


def compute_torque_cadence_quadrants(
    watts: list[float],
    cadence: list[float],
    cp_watts: float,
    ref_cadence: float = 88.0,
) -> dict[str, Any]:
    """Neuromuscular Torque-Cadence (`tau_t = P_t / omega_t`) and Coggan Q1–Q4 distribution."""
    n = min(len(watts or []), len(cadence or []))
    if n == 0:
        return {}

    ped_cads: list[float] = []
    ped_torques: list[float] = []
    ped_watts: list[float] = []
    peak_torque = 0.0

    omega_ref = 2.0 * math.pi * (ref_cadence / 60.0)
    tau_ref = (cp_watts / omega_ref) if cp_watts and cp_watts > 0 else 30.0
    q1 = q2 = q3 = q4 = 0

    for i in range(n):
        w = float(watts[i] or 0.0)
        c = float(cadence[i] or 0.0)
        if w <= 10.0 or c < 30.0 or c > 210.0:
            continue
        omega = 2.0 * math.pi * (c / 60.0)
        tau = w / omega
        ped_cads.append(c)
        ped_torques.append(tau)
        ped_watts.append(w)
        if c >= 40.0 and tau > peak_torque:
            peak_torque = tau

        if tau >= tau_ref and c >= ref_cadence:
            q1 += 1
        elif tau >= tau_ref and c < ref_cadence:
            q2 += 1
        elif tau < tau_ref and c < ref_cadence:
            q3 += 1
        else:
            q4 += 1

    total_ped = len(ped_cads)
    if total_ped == 0:
        return {}

    p_max = max(ped_watts)
    high_p_cads = [c for w, c in zip(ped_watts, ped_cads) if w >= 0.90 * p_max and c >= 50.0]
    f_opt = int(round(sum(high_p_cads) / len(high_p_cads))) if high_p_cads else int(round(sum(ped_cads) / total_ped))

    return {
        "avg_cadence": int(round(sum(ped_cads) / total_ped)),
        "avg_torque_nm": round(sum(ped_torques) / total_ped, 1),
        "peak_torque_nm": round(peak_torque, 1),
        "f_opt_rpm": f_opt,
        "quadrants": {
            "q1_pct": round((q1 / total_ped) * 100.0, 1),
            "q2_pct": round((q2 / total_ped) * 100.0, 1),
            "q3_pct": round((q3 / total_ped) * 100.0, 1),
            "q4_pct": round((q4 / total_ped) * 100.0, 1),
        },
    }


# ---------------------------------------------------------------------------
# 3. Metabolic Profiling, Honest Glycolytic Index, FatMax & Substrate Fueling
# ---------------------------------------------------------------------------

def compute_daniels_vdot(dist_m: float, time_s: float) -> float | None:
    """Daniels & Gilbert (1979) VDOT estimation from running race/split distance (m) and time (s)."""
    if dist_m < 1000.0 or time_s <= 0:
        return None
    t_min = time_s / 60.0
    v_m_min = dist_m / t_min
    vo2 = -4.60 + 0.182258 * v_m_min + 0.000104 * (v_m_min ** 2)
    pct_max = 0.8 + 0.1894393 * math.exp(-0.012778 * t_min) + 0.2989558 * math.exp(-0.1932605 * t_min)
    if pct_max <= 0.2 or vo2 <= 10.0:
        return None
    return round(vo2 / pct_max, 1)


def compute_metabolic_profile(
    mmp_dict: dict[str, int | float],
    cp_watts: float | None,
    w_prime_j: float | None,
    weight_kg: float,
    age: int | None = None,
    sex: str = "neutral",
    hr_max: int | None = None,
    rhr: int | None = None,
    best_paces: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Lab-free VO2max (Storer 1990 + Daniels VDOT + Uth 2004), Honest Glycolytic Index, and cycling FatMax window."""
    bw = weight_kg if weight_kg and weight_kg > 25.0 else 70.0
    eff_age = age if age and 14 <= age <= 90 else 35

    # Strictly require real cycling 5m power for Storer cycling VO2max and cycling FatMax watts
    map_5m = float((mmp_dict or {}).get("5m") or 0.0)
    map_estimated = False

    vo2_storer = None
    if map_5m > 0:
        vo2_m = (10.51 * map_5m + 6.35 * bw - 10.49 * eff_age + 519.3) / bw
        vo2_f = (9.39 * map_5m + 7.70 * bw - 5.88 * eff_age + 136.7) / bw
        if sex == "male":
            vo2_storer = round(vo2_m, 1)
        elif sex == "female":
            vo2_storer = round(vo2_f, 1)
        else:
            vo2_storer = round((vo2_m + vo2_f) / 2.0, 1)

    vo2_uth = None
    if hr_max and rhr and hr_max > rhr >= 30:
        vo2_uth = round(15.3 * (float(hr_max) / float(rhr)), 1)

    vdot = None
    for d_lbl, dist_m in (("5km", 5000.0), ("10km", 10000.0), ("3km", 3000.0)):
        pinfo = (best_paces or {}).get(d_lbl)
        spk, _fmt = _extract_pace_spk(pinfo)
        if spk and spk > 0:
            cand = compute_daniels_vdot(dist_m, spk * (dist_m / 1000.0))
            if cand and (vdot is None or cand > vdot):
                vdot = cand

    vo2_est = vo2_storer or vdot or vo2_uth
    vo2_source = "storer" if vo2_storer else ("vdot" if vdot else ("uth" if vo2_uth else None))

    # Honest Glycolytic Index (cycling power curve only; never fabricate mmol/L/s VLamax)
    wp_kj_kg = round((w_prime_j / 1000.0) / bw, 2) if (map_5m > 0 and w_prime_j and w_prime_j > 0) else None
    p15 = float((mmp_dict or {}).get("15s") or 0.0)
    p5m_raw = map_5m
    p15s_p5m = round(p15 / p5m_raw, 2) if p15 > 0 and p5m_raw > 0 else None
    cp_map = round(float(cp_watts) / p5m_raw, 2) if cp_watts and cp_watts > 0 and p5m_raw > 0 else None

    gly_band: str | None = None
    if cp_map is not None or wp_kj_kg is not None or p15s_p5m is not None:
        high_g = 0
        low_g = 0
        if cp_map is not None:
            if cp_map < 0.78:
                high_g += 2
            elif cp_map > 0.85:
                low_g += 2
        if wp_kj_kg is not None:
            if wp_kj_kg >= 0.32:
                high_g += 1
            elif wp_kj_kg <= 0.22:
                low_g += 1
        if p15s_p5m is not None:
            if p15s_p5m >= 2.65:
                high_g += 1
            elif p15s_p5m <= 2.10:
                low_g += 1
        if high_g > low_g and high_g >= 2:
            gly_band = "High (Punchy/Glycolytic)"
        elif low_g > high_g and low_g >= 2:
            gly_band = "Low (Diesel/Economical)"
        else:
            gly_band = "Moderate"

    fatmax_w = None
    if map_5m > 0:
        fatmax_w = (int(round(0.55 * map_5m)), int(round(0.72 * map_5m)))

    return {
        "vo2max_est": vo2_est,
        "vo2max_source": vo2_source,
        "vo2max_storer": vo2_storer,
        "vo2max_map_estimated": map_estimated,
        "vo2max_uth": vo2_uth,
        "vo2max_vdot": vdot,
        "running_vdot": vdot,
        "w_prime_kj_kg": wp_kj_kg,
        "p15s_p5m": p15s_p5m,
        "cp_map_ratio": cp_map,
        "glycolytic_band": gly_band,
        "fatmax_watts": fatmax_w,
    }


def _fat_energy_fraction(rel_vo2: float) -> float:
    """Piecewise Achten & Jeukendrup (2002) fat energy share vs fraction of VO2max (`u = P / MAP_5m`)."""
    u = max(0.0, rel_vo2)
    if u <= 0.35:
        return 0.65
    if u <= 0.62:
        # FatMax plateau ~55-70% of metabolic energy
        return 0.62
    if u < 0.88:
        # Crossover decline toward 0% fat at >=88% VO2max (RER >= 1.00)
        return max(0.0, 0.62 * (0.88 - u) / (0.88 - 0.62))
    return 0.0


def compute_substrate_fueling(
    watts: list[float] | None = None,
    avg_watts: float = 0.0,
    duration_s: float = 0.0,
    cp_watts: float = 275.0,
    map_5m_w: float | None = None,
    if_val: float | None = None,
) -> dict[str, Any]:
    """Gross-efficiency (~24%) CHO/Fat oxidation (`g`) and glycogen-sparing fueling target (`g/h`)."""
    eff_cp = cp_watts if cp_watts and cp_watts > 0 else 250.0
    eff_map = map_5m_w if map_5m_w and map_5m_w > 0 else (eff_cp / 0.83)
    ge = 0.24  # ~24% gross mechanical efficiency

    cho_kcal = 0.0
    fat_kcal = 0.0
    dur = int(len(watts)) if watts else int(round(duration_s))

    if watts:
        for raw_p in watts:
            p = max(0.0, float(raw_p or 0.0))
            if p <= 0.0:
                continue
            kcal_s = (p / ge) / 4184.0
            f_share = _fat_energy_fraction(p / eff_map)
            fat_kcal += kcal_s * f_share
            cho_kcal += kcal_s * (1.0 - f_share)
    elif avg_watts > 0 and dur > 0:
        total_kcal_est = ((avg_watts * dur) / ge) / 4184.0
        f_share = _fat_energy_fraction(avg_watts / eff_map)
        fat_kcal = total_kcal_est * f_share
        cho_kcal = total_kcal_est * (1.0 - f_share)

    total_kcal = int(round(cho_kcal + fat_kcal))
    cho_g = int(round(cho_kcal / 4.0))
    fat_g = int(round(fat_kcal / 9.0))
    dur_min = dur / 60.0
    eff_if = if_val if if_val is not None else ((avg_watts / eff_cp) if avg_watts > 0 else 0.70)

    if dur_min < 60 and cho_g <= 120:
        target_gh = 0
        rec = "0–30 g/h (water/electrolytes; endogenous glycogen sufficient)"
    elif dur_min <= 90 and cho_g <= 250:
        target_gh = 45
        rec = "30–60 g/h CHO (single-source glucose/maltodextrin)"
    elif cho_g > 350 or (dur_min > 150 and eff_if >= 0.78):
        target_gh = 100
        rec = "90–120 g/h CHO (1:0.8 maltodextrin:fructose dual-transporter to protect ~2000 kcal glycogen store)"
    elif eff_if >= 0.78 or dur_min > 150 or cho_g > 300:
        target_gh = 90
        rec = "80–90 g/h CHO (1:0.8 maltodextrin:fructose recommended)"
    else:
        target_gh = 60
        rec = "60 g/h CHO + electrolytes"

    return {
        "total_kcal": total_kcal,
        "cho_burn_g": cho_g,
        "fat_burn_g": fat_g,
        "fueling_g_h": target_gh,
        "fueling_recommendation": rec,
    }


# ---------------------------------------------------------------------------
# 4. Multi-Tier Durability, Steady-State `Pw:Hr` & Environmental Adjustments
# ---------------------------------------------------------------------------

def compute_multi_tier_durability(
    watts: list[float],
    weight_kg: float,
    cp_watts: float,
) -> dict[str, dict[str, int]]:
    """Body-weight-normalized fatigued MMP tiers (`>15`, `>25`, `>35 kJ/kg` + `>5 kJ/kg above CP`)."""
    n = len(watts)
    if not n:
        return {}
    bw = weight_kg if weight_kg and weight_kg > 25.0 else 70.0
    eff_cp = cp_watts if cp_watts and cp_watts > 0 else 250.0

    thresholds_total = {
        "15kj_kg": 15_000.0 * bw,
        "25kj_kg": 25_000.0 * bw,
        "35kj_kg": 35_000.0 * bw,
    }
    thresh_above_cp = 5_000.0 * bw

    idx_map: dict[str, int | None] = {k: None for k in ("15kj_kg", "25kj_kg", "35kj_kg", "5kj_above_cp_kg")}
    cum_j = 0.0
    cum_above_j = 0.0

    for i, raw_w in enumerate(watts):
        w = max(0.0, float(raw_w or 0.0))
        cum_j += w
        if w > eff_cp:
            cum_above_j += (w - eff_cp)
        for k, th in thresholds_total.items():
            if idx_map[k] is None and cum_j >= th:
                idx_map[k] = i + 1
        if idx_map["5kj_above_cp_kg"] is None and cum_above_j >= thresh_above_cp:
            idx_map["5kj_above_cp_kg"] = i + 1

    dur_subset = (("5s", 5), ("15s", 15), ("1m", 60), ("5m", 300), ("10m", 600), ("20m", 1200), ("60m", 3600))
    out: dict[str, dict[str, int]] = {}
    for k, start_idx in idx_map.items():
        if start_idx is not None and start_idx < n:
            peaks = mmp_from_watts(watts[start_idx:], durations=dur_subset)
            if peaks:
                out[k] = peaks
    return out


def compute_steady_state_decoupling(
    watts: list[float],
    hr: list[float],
    cp_watts: float,
) -> float | None:
    """Compute `Pw:Hr` aerobic decoupling (%) strictly on steady sub-CP segments (excluding coasting & surges)."""
    n = min(len(watts or []), len(hr or []))
    if n < 1200:
        return None
    eff_cp = cp_watts if cp_watts and cp_watts > 0 else 250.0
    start_i = 600 if n >= 2400 else 180
    low_w = max(50.0, 0.40 * eff_cp)
    high_w = 1.02 * eff_cp

    steady_pairs: list[tuple[float, float]] = []
    post_surge_cooldown = 0
    for i in range(start_i, n):
        w = float(watts[i] or 0.0)
        h = float(hr[i] or 0.0)
        if w > high_w:
            post_surge_cooldown = 30  # exclude 30s elevated HR tail after supra-CP surge
            continue
        if post_surge_cooldown > 0:
            post_surge_cooldown -= 1
            continue
        if low_w <= w <= high_w and 75.0 <= h <= 220.0:
            steady_pairs.append((w, h))

    if len(steady_pairs) < 600:
        return None
    mid = len(steady_pairs) // 2
    p1, p2 = steady_pairs[:mid], steady_pairs[mid:]
    w1 = sum(x[0] for x in p1) / len(p1)
    h1 = sum(x[1] for x in p1) / len(p1)
    w2 = sum(x[0] for x in p2) / len(p2)
    h2 = sum(x[1] for x in p2) / len(p2)
    if h1 <= 75.0 or h2 <= 75.0 or w1 <= 40.0:
        return None
    ef1 = w1 / h1
    ef2 = w2 / h2
    return round(((ef1 - ef2) / ef1) * 100.0, 1)


def compute_environment_adjustments(
    altitude: list[float] | None,
    temp: list[float] | None,
    cp_watts: float | None = None,
    w_prime_kj: float | None = None,
) -> dict[str, Any]:
    """Townsend et al. (2017) 2-segment hypoxia adjustment (`CP` >1500m, `W'` >2760m, `tau_W'` mult) and >25°C thermal drift."""
    out: dict[str, Any] = {}
    if altitude:
        valid_alt = [float(a) for a in altitude if a is not None and -200.0 <= float(a) <= 6000.0]
        if valid_alt:
            avg_m = sum(valid_alt) / len(valid_alt)
            max_m = max(valid_alt)
            out["elev_avg_m"] = int(round(avg_m))
            out["elev_max_m"] = int(round(max_m))
            tw = pillars_engine.compute_townsend_altitude(avg_m, cp_watts=cp_watts, w_prime_kj=w_prime_kj)
            out["hypoxia_loss_pct"] = tw["cp_loss_pct"]
            out["w_prime_altitude_pct"] = tw["w_prime_pct"]
            out["tau_w_altitude_mult"] = tw["tau_w_altitude_mult"]
            if tw.get("cp_altitude_w") is not None:
                out["cp_alt_adjusted_w"] = tw["cp_altitude_w"]
            if tw.get("w_prime_altitude_kj") is not None:
                out["w_prime_alt_adjusted_kj"] = tw["w_prime_altitude_kj"]

    if temp:
        valid_t = [float(t) for t in temp if t is not None and -30.0 <= float(t) <= 60.0]
        if valid_t:
            avg_c = round(sum(valid_t) / len(valid_t), 1)
            max_c = round(max(valid_t), 1)
            out["temp_c"] = avg_c
            out["temp_max_c"] = max_c
            out["thermal_drift"] = bool(avg_c > 25.0 or max_c >= 28.0)

    return out


def enrich_cycling_peak(
    watts: list[float],
    hr: list[float],
    window_sec: int,
) -> dict[str, Any] | None:
    """Locate the best `window_sec` cycling power effort and enrich it with pre-load, VI, split, and HR."""
    n = len(watts)
    if n < window_sec or window_sec <= 0:
        return None
    clean_w = [max(0.0, float(x or 0.0)) for x in watts]
    win_sum = sum(clean_w[:window_sec])
    best_sum = win_sum
    best_start = 0
    for i in range(1, n - window_sec + 1):
        win_sum += clean_w[i + window_sec - 1] - clean_w[i - 1]
        if win_sum > best_sum:
            best_sum = win_sum
            best_start = i
    avg_w = best_sum / window_sec
    if avg_w <= 0:
        return None

    end_s = best_start + window_sec
    kj_before = int(round(sum(clean_w[:best_start]) / 1000.0))
    lead_start = max(0, best_start - 600)
    lead_slice = clean_w[lead_start:best_start]
    lead_in_w = int(round(sum(lead_slice) / len(lead_slice))) if lead_slice else None

    seg_w = clean_w[best_start:end_s]
    if window_sec >= 30:
        r30 = sum(seg_w[:30])
        f_sum = (r30 / 30.0) ** 4
        cnt = 1
        for k in range(30, window_sec):
            r30 += seg_w[k] - seg_w[k - 30]
            f_sum += (r30 / 30.0) ** 4
            cnt += 1
        seg_np = (f_sum / cnt) ** 0.25
        vi = round(seg_np / avg_w, 2)
    else:
        vi = 1.0

    half = window_sec // 2
    first_w = int(round(sum(seg_w[:half]) / half)) if half > 0 else int(round(avg_w))
    second_w = int(round(sum(seg_w[half:]) / max(1, window_sec - half)))
    drift_w = second_w - first_w

    avg_hr = None
    max_hr = None
    if len(hr) == n:
        hr_seg = [float(x) for x in hr[best_start:end_s] if x and float(x) > 30.0]
        if hr_seg:
            avg_hr = int(round(sum(hr_seg) / len(hr_seg)))
            max_hr = int(round(max(hr_seg)))

    return {
        "avg_w": int(round(avg_w)),
        "start_s": best_start,
        "kj_before": kj_before,
        "lead_in_w": lead_in_w,
        "vi": vi,
        "first_half_w": first_w,
        "second_half_w": second_w,
        "drift_w": drift_w,
        "avg_hr": avg_hr,
        "max_hr": max_hr,
    }


def enrich_running_peak(
    vel: list[float],
    hr: list[float],
    dist_m: float,
) -> dict[str, Any] | None:
    """Locate the fastest `dist_m` running effort and enrich it with prior distance, lead-in pace, split, and HR."""
    n = len(vel)
    if n < 30 or dist_m <= 0:
        return None
    clean_v = [max(0.0, float(x or 0.0)) for x in vel]
    pref_d = [0.0] * (n + 1)
    for i, v in enumerate(clean_v):
        pref_d[i + 1] = pref_d[i] + v
    if pref_d[-1] < dist_m:
        return None

    best_sec = None
    best_i = 0
    best_j = 0
    j = 0
    for i in range(n):
        while j < n and (pref_d[j] - pref_d[i]) < dist_m:
            j += 1
        if (pref_d[j] - pref_d[i]) >= dist_m:
            sec = j - i
            if best_sec is None or sec < best_sec:
                best_sec = sec
                best_i = i
                best_j = j
    if not best_sec or best_sec <= 0:
        return None

    sec_per_km = round(best_sec / (dist_m / 1000.0), 1)
    km_before = round(pref_d[best_i] / 1000.0, 2)

    lead_in_pace = None
    if best_i >= 60:
        lead_start = max(0, best_i - 600)
        lead_dist = pref_d[best_i] - pref_d[lead_start]
        lead_sec = best_i - lead_start
        if lead_dist >= 100.0 and lead_sec > 0:
            lead_spk = lead_sec / (lead_dist / 1000.0)
            if 120.0 <= lead_spk <= 900.0:
                lead_in_pace = format_pace(lead_spk)

    mid = best_i + (best_j - best_i) // 2
    d1 = pref_d[mid] - pref_d[best_i]
    t1 = mid - best_i
    d2 = pref_d[best_j] - pref_d[mid]
    t2 = best_j - mid
    first_spk = (t1 / (d1 / 1000.0)) if d1 > 50 else sec_per_km
    second_spk = (t2 / (d2 / 1000.0)) if d2 > 50 else sec_per_km
    split_delta_s = round(second_spk - first_spk, 1)

    avg_hr = None
    max_hr = None
    if len(hr) == n:
        hr_seg = [float(x) for x in hr[best_i:best_j] if x and float(x) > 30.0]
        if hr_seg:
            avg_hr = int(round(sum(hr_seg) / len(hr_seg)))
            max_hr = int(round(max(hr_seg)))

    return {
        "sec_per_km": sec_per_km,
        "fmt": format_pace(sec_per_km),
        "start_s": best_i,
        "km_before": km_before,
        "lead_in_pace": lead_in_pace,
        "first_half_pace": format_pace(first_spk),
        "second_half_pace": format_pace(second_spk),
        "split_delta_s": split_delta_s,
        "avg_hr": avg_hr,
        "max_hr": max_hr,
    }


def compute_stream_metrics(
    streams: dict[str, Any],
    ftp_watts: int = 275,
    weight_kg: float = 67.0,
    sport: str = "cycling",
    cp_watts: float | None = None,
    w_prime_j: float | None = None,
    device_watts: bool | None = None,
    title: str = "",
    creatine_flag: bool | None = None,
    tau_w_mult: float = 1.0,
) -> dict[str, Any]:
    """Full 0-token 1Hz stream analyzer for cycling & running.

    Cycling power metrics (`peaks_fresh`, `peaks_fatigued`, `peaks_durability`, `np_w`, `if`,
    `tss`, `w_bal`, `torque`, steady `Pw:Hr`, CHO/Fat watts fueling) are ONLY computed when
    `sport == 'cycling'` and `device_watts is not False`.
    """
    watts = [float(x or 0.0) for x in (streams.get("watts") or [])]
    hr = [float(x or 0.0) for x in (streams.get("heartrate") or [])]
    cad = [float(x or 0.0) for x in (streams.get("cadence") or [])]
    vel = [float(x or 0.0) for x in (streams.get("velocity_smooth") or [])]
    alt = streams.get("altitude") or []
    tmp = streams.get("temp") or []

    norm_sport = str(sport or "cycling").strip().lower()
    valid_cycling_watts = (norm_sport == "cycling") and (device_watts is not False)

    eff_cp = float(cp_watts or ftp_watts or 275)
    eff_wp = float(w_prime_j or 20000.0)
    out: dict[str, Any] = {}

    if watts and valid_cycling_watts:
        watts, spike_meta = pillars_engine.filter_power_spikes(
            watts,
            cadence=cad if len(cad) == len(watts) else None,
        )
        out["spike_filter_version"] = int(spike_meta.get("spike_filter_version") or pillars_engine.SPIKE_FILTER_VERSION)
        if spike_meta.get("spike_count"):
            out["spike_count"] = spike_meta["spike_count"]
        if spike_meta.get("locked_for_records"):
            out["locked_for_records"] = True
        n = len(watts)
        joules = sum(max(0.0, w) for w in watts)
        out["work_kj"] = int(round(joules / 1000.0))
        out["work_kj_kg"] = round((joules / 1000.0) / max(30.0, weight_kg), 1)
        out["avg_w"] = int(round(joules / n))

        if n >= 30:
            w_sum = sum(watts[:30])
            fourth_sum = (max(0.0, w_sum) / 30.0) ** 4
            cnt = 1
            for i in range(30, n):
                w_sum += watts[i] - watts[i - 30]
                fourth_sum += (max(0.0, w_sum) / 30.0) ** 4
                cnt += 1
            np_w = int(round((fourth_sum / cnt) ** 0.25))
        else:
            np_w = out["avg_w"]
        out["np_w"] = np_w

        ref_thresh = float(ftp_watts or eff_cp)
        if ref_thresh > 0:
            if_val = round(np_w / ref_thresh, 2)
            out["if"] = if_val
            out["tss"] = int(round((n * np_w * if_val) / (ref_thresh * 3600.0) * 100.0))

        out["peaks_fresh"] = mmp_from_watts(watts)
        out["t_alac_s"] = pillars_engine.detect_sprint_t_alac(watts)

        # Legacy >1500 kJ fatigued MMP (preserved for backward compatibility)
        cum_j = 0.0
        idx_1500 = None
        for i, w in enumerate(watts):
            cum_j += max(0.0, w)
            if cum_j >= 1_500_000.0:
                idx_1500 = i + 1
                break
        out["peaks_fatigued"] = mmp_from_watts(watts[idx_1500:]) if (idx_1500 is not None and idx_1500 < n) else {}

        # Multi-tier kJ/kg + >CP durability
        dur_tiers = compute_multi_tier_durability(watts, weight_kg=weight_kg, cp_watts=eff_cp)
        if dur_tiers:
            out["peaks_durability"] = dur_tiers

        # Skiba W'bal + Chorley Dynamic Bi-Exponential W'bal 1Hz ODEs + 3m/2m/3m Reconstitution Detection
        wbal = compute_skiba_w_bal(watts, cp_watts=eff_cp, w_prime_j=eff_wp)
        chorley = pillars_engine.compute_chorley_w_bal(
            watts,
            cp_watts=eff_cp,
            w_prime_j=eff_wp,
            fc_fraction=(0.43 if creatine_flag is True else 0.40),
            tau_mult=float(tau_w_mult or 1.0),
        )
        if wbal.get("w_bal_min_pct") is not None:
            out["w_bal_min_pct"] = wbal["w_bal_min_pct"]
            out["matches_burned"] = wbal["matches_burned"]
            out["kj_above_cp"] = wbal["kj_above_cp"]
        if chorley.get("w_bal_min_pct") is not None:
            out["w_bal_chorley_min_pct"] = chorley["w_bal_min_pct"]
            out["kj_sub_cp"] = chorley["kj_sub_cp"]
        rec_test = pillars_engine.detect_w_reconstitution_test(
            watts,
            cp_watts=eff_cp,
            w_prime_j=eff_wp,
            creatine_flag=creatine_flag,
            title=title,
        )
        if rec_test:
            out["w_reconst_test"] = rec_test

        # Steady-state filtered Pw:Hr decoupling
        if len(hr) == n:
            ss_dec = compute_steady_state_decoupling(watts, hr, cp_watts=eff_cp)
            if ss_dec is not None:
                out["decoupling_pct"] = ss_dec
                out["steady_decoupling_pct"] = ss_dec

        # Neuromuscular Torque-Cadence, Q1–Q4, Sprint T(C) Slope (with ERG filter), & Cadence Fade
        if cad:
            tc = compute_torque_cadence_quadrants(watts, cad, cp_watts=eff_cp)
            out.update(tc)
            stv = pillars_engine.extract_sprint_torque_velocity(watts, cad)
            if stv:
                out.update(stv)
            if len(cad) >= 2400:
                c_early = [c for w, c in zip(watts[300:1500], cad[300:1500]) if w >= 0.50 * eff_cp and c >= 50.0]
                c_late = [c for w, c in zip(watts[-1200:], cad[-1200:]) if w >= 0.50 * eff_cp and c >= 50.0]
                if len(c_early) >= 120 and len(c_late) >= 120:
                    out["cadence_drop_fatigued_rpm"] = round((sum(c_early) / len(c_early)) - (sum(c_late) / len(c_late)), 1)

        # Substrate oxidation & fueling recommendation
        map_5m = float((out["peaks_fresh"] or {}).get("5m") or (eff_cp / 0.83))
        sub = compute_substrate_fueling(watts=watts, cp_watts=eff_cp, map_5m_w=map_5m, if_val=out.get("if"))
        out["cho_burn_g"] = sub["cho_burn_g"]
        out["fat_burn_g"] = sub["fat_burn_g"]
        out["fueling_g_h"] = sub["fueling_g_h"]

        # Enriched Rider DNA key peaks (0 LLM tokens, cached in activities.json)
        e_peaks: dict[str, Any] = {}
        for ep_lbl, ep_sec in (("3m", 180), ("5m", 300), ("20m", 1200)):
            ep_data = enrich_cycling_peak(watts, hr if len(hr) == n else [], ep_sec)
            if ep_data:
                e_peaks[ep_lbl] = ep_data
        if e_peaks:
            out["enriched_peaks"] = e_peaks

    if hr:
        valid_hr = [x for x in hr if x > 30]
        if valid_hr:
            out["avg_hr"] = int(round(sum(valid_hr) / len(valid_hr)))
            out["max_hr"] = int(round(max(valid_hr)))

    env = compute_environment_adjustments(alt, tmp, cp_watts=eff_cp if valid_cycling_watts else None)
    out.update(env)

    if norm_sport == "running" and vel:
        n_v = len(vel)
        pref_d = [0.0] * (n_v + 1)
        for i, v in enumerate(vel):
            pref_d[i + 1] = pref_d[i] + max(0.0, v)
        best_paces: dict[str, dict[str, Any]] = {}
        for d_lbl, dist_m in RUN_SPLIT_DISTANCES:
            if pref_d[-1] < dist_m:
                continue
            best_sec = None
            j = 0
            for i in range(n_v):
                while j < n_v and (pref_d[j] - pref_d[i]) < dist_m:
                    j += 1
                if (pref_d[j] - pref_d[i]) >= dist_m:
                    sec = j - i
                    if best_sec is None or sec < best_sec:
                        best_sec = sec
            if best_sec and best_sec > 0:
                sec_per_km = best_sec / (dist_m / 1000.0)
                best_paces[d_lbl] = {"sec_per_km": round(sec_per_km, 1), "fmt": format_pace(sec_per_km)}
        if best_paces:
            out["best_paces"] = best_paces
        e_run_peaks: dict[str, Any] = {}
        for rd_lbl, rd_m in (("1km", 1000.0), ("3km", 3000.0), ("5km", 5000.0)):
            erp = enrich_running_peak(vel, hr if len(hr) == n_v else [], rd_m)
            if erp:
                e_run_peaks[rd_lbl] = erp
        if e_run_peaks:
            out["enriched_run_peaks"] = e_run_peaks

        # Running Equivalence Bridge: Minetti grade cost, Coggan/Palladino RE & Morin leg-spring stiffness k_leg
        grades = streams.get("grade_smooth") or streams.get("grade") or []
        if grades:
            g_vals = [float(g) / 100.0 for g in grades if g is not None and -35.0 <= float(g) <= 35.0]
            if g_vals:
                costs = [pillars_engine.minetti_running_cost_j_kg_m(g) for g in g_vals]
                out["run_minetti_avg_j_kg_m"] = round(sum(costs) / len(costs), 2)
                downhill_s = sum(1 for g in g_vals if g <= -0.06)
                if downhill_s >= 60:
                    out["run_steep_downhill_min"] = round(downhill_s / 60.0, 1)

        run_watts = streams.get("watts") or []
        active_v = [float(v) for v in vel if v and float(v) > 1.5]
        if run_watts and active_v:
            active_p = [float(p) for p in run_watts if p and float(p) > 50.0]
            if active_p:
                re_val = pillars_engine.compute_running_effectiveness(
                    sum(active_v) / len(active_v), sum(active_p) / len(active_p), weight_kg
                )
                if re_val is not None:
                    out["run_re_kg_n"] = re_val

        gct_s = streams.get("contact_time_s") or streams.get("ground_contact_time_s") or []
        flt_s = streams.get("flight_time_s") or []
        height_cm = float(streams.get("height_cm") or 180.0)
        if gct_s and flt_s and len(gct_s) == len(flt_s) and len(gct_s) == n_v:
            k_series = [
                pillars_engine.compute_morin_leg_stiffness(weight_kg, height_cm, float(v), float(tc), float(tf))
                for v, tc, tf in zip(vel, gct_s, flt_s)
                if v and float(v) > 1.5 and tc and float(tc) > 0.10 and tf is not None
            ]
            k_valid = [k for k in k_series if k is not None]
            if k_valid:
                out["run_k_leg_kn_m"] = round(sum(k_valid) / len(k_valid), 2)
                if len(k_valid) >= 20:
                    q = max(5, len(k_valid) // 4)
                    k_early = sum(k_valid[:q]) / q
                    k_late = sum(k_valid[-q:]) / q
                    if k_early > 1.0:
                        out["run_k_leg_drop_pct"] = round(max(0.0, ((k_early - k_late) / k_early) * 100.0), 1)

    return out


# ---------------------------------------------------------------------------
# 5. Cross-Sport Systemic Load (`TSS`, `rTSS`, `TRIMP/hrTSS`, `sRPE`) & PMC
# ---------------------------------------------------------------------------

def _extract_rpe_from_activity(act: dict[str, Any]) -> float | None:
    if act.get("rpe") is not None:
        try:
            v = float(act["rpe"])
            if 1.0 <= v <= 10.0:
                return v
        except (TypeError, ValueError):
            pass
    fb = str(act.get("feedback") or "")
    m = re.search(r"\brpe\s*[:=]?\s*(\d{1,2}(?:[.,]\d)?)\s*(?:/\s*10)?\b", fb, re.I)
    if m:
        v = float(m.group(1).replace(",", "."))
        if 1.0 <= v <= 10.0:
            return v
    return None


def compute_banister_hrtss(
    duration_min: float,
    avg_hr: float,
    hr_rest: float = 52.0,
    hr_max: float = 190.0,
    lthr: float | None = None,
    sex: str = "neutral",
) -> float:
    """Banister exponential TRIMP normalized to 1 hour at LTHR = 100 hrTSS."""
    if duration_min <= 0 or avg_hr <= hr_rest or hr_max <= hr_rest + 10:
        return 0.0
    eff_lthr = lthr if (lthr and hr_rest < lthr < hr_max) else (hr_rest + 0.85 * (hr_max - hr_rest))
    hrr = max(0.0, min(1.0, (avg_hr - hr_rest) / (hr_max - hr_rest)))
    hrr_thr = max(0.2, min(0.98, (eff_lthr - hr_rest) / (hr_max - hr_rest)))

    def _y(r: float) -> float:
        ym = 0.64 * math.exp(1.92 * r)
        yf = 0.86 * math.exp(1.67 * r)
        if sex == "male":
            return ym
        if sex == "female":
            return yf
        return 0.5 * (ym + yf)

    trimp = duration_min * hrr * _y(hrr)
    trimp_1h_thr = 60.0 * hrr_thr * _y(hrr_thr)
    if trimp_1h_thr <= 1e-6:
        return 0.0
    return round((trimp / trimp_1h_thr) * 100.0, 1)


def compute_activity_load(
    act: dict[str, Any],
    profile: dict[str, Any] | None = None,
    cs_mps: float | None = None,
    cp_watts: float | None = None,
) -> tuple[float, str]:
    """Return `(systemic_tss, method)` across cycling, running, HR-only, and strength."""
    prof = profile or {}
    dur_min = float(act.get("duration_min") or 0.0)
    if dur_min <= 0:
        return 0.0, "none"
    dur_h = dur_min / 60.0
    sport = str(act.get("sport") or "cycling").lower()

    # 1. Power-based Coggan TSS (ONLY for valid cycling power activities; never wrist running watts or virtual watts)
    if is_valid_cycling_power_activity(act):
        if act.get("tss") is not None and float(act["tss"]) > 0:
            return round(float(act["tss"]), 1), "power_tss"
        np_w = float(act.get("np_w") or act.get("avg_w") or 0.0)
        thresh_w = float(cp_watts or prof.get("cp_w") or prof.get("ftp_w") or 275.0)
        if np_w > 0 and thresh_w > 0:
            if_v = np_w / thresh_w
            return round(dur_h * (if_v ** 2) * 100.0, 1), "power_tss"

    # 2. Running Pace-based rTSS (with elevation grade equivalent)
    dist_km = float(act.get("distance_km") or 0.0)
    eff_cs = cs_mps or prof.get("cs_mps")
    if sport == "running" and dist_km > 0.2 and eff_cs and eff_cs > 1.5:
        elev_m = float(act.get("elevation_m") or 0.0)
        ngp_dist_m = dist_km * 1000.0 + 4.0 * max(0.0, elev_m)
        vel_mps = ngp_dist_m / (dur_min * 60.0)
        if_run = min(1.5, max(0.3, vel_mps / float(eff_cs)))
        return round(dur_h * (if_run ** 2) * 100.0, 1), "rtss"

    # 3. Strength / Gym Foster sRPE load -> systemic TSS (~45-80 TSS/h)
    rpe = _extract_rpe_from_activity(act)
    if sport == "strength":
        eff_rpe = rpe if rpe is not None else 6.0
        return round(dur_h * (15.0 + 7.5 * eff_rpe), 1), "srpe_tss"

    # 4. HR-based Banister TRIMP -> hrTSS
    avg_hr = float(act.get("avg_hr") or 0.0)
    if avg_hr >= 80.0:
        hr_rest = float(prof.get("rhr") or 52.0)
        hr_max = float(prof.get("hr_max") or 190.0)
        hrtss = compute_banister_hrtss(
            dur_min, avg_hr, hr_rest=hr_rest, hr_max=hr_max,
            lthr=prof.get("lthr"), sex=str(prof.get("sex") or "neutral"),
        )
        if hrtss > 0:
            return hrtss, "hrtss"

    # 5. Running fallback when CS not yet calibrated (pace heuristic) or sRPE fallback
    if sport == "running" and dist_km > 0.2:
        vel_mps = (dist_km * 1000.0) / (dur_min * 60.0)
        if_est = min(1.35, max(0.45, vel_mps / 3.8))
        return round(dur_h * (if_est ** 2) * 100.0, 1), "rtss_est"

    eff_rpe = rpe if rpe is not None else 5.0
    return round(dur_h * (12.0 + 7.0 * eff_rpe), 1), "srpe_tss"


def compute_pmc_metrics(
    activities: list[dict[str, Any]],
    profile: dict[str, Any] | None = None,
    cs_mps: float | None = None,
    cp_watts: float | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Compute longitudinal daily `CTL` (42d), `ATL` (7d), `TSB`, `Ramp Rate`, `ACWR`, `Monotony`, and `Strain`."""
    ref_today = today or dt.date.today()
    daily_load: dict[dt.date, float] = {}
    earliest = ref_today - dt.timedelta(days=120)

    for a in activities or []:
        if not isinstance(a, dict) or not a.get("date"):
            continue
        try:
            d = dt.date.fromisoformat(str(a["date"])[:10])
        except ValueError:
            continue
        if d > ref_today:
            continue
        if d < earliest:
            earliest = d
        tss_val, _method = compute_activity_load(a, profile=profile, cs_mps=cs_mps, cp_watts=cp_watts)
        daily_load[d] = daily_load.get(d, 0.0) + tss_val

    ctl = 0.0
    atl = 0.0
    ctl_hist: dict[dt.date, float] = {}
    daily_map: dict[str, dict[str, Any]] = {}
    series_42d: list[dict[str, Any]] = []

    span_days = (ref_today - earliest).days
    for step in range(span_days + 1):
        cur_d = earliest + dt.timedelta(days=step)
        ld = daily_load.get(cur_d, 0.0)
        ctl = ctl + (ld - ctl) / 42.0
        atl = atl + (ld - atl) / 7.0
        tsb = ctl - atl
        ctl_hist[cur_d] = ctl
        d_iso = cur_d.isoformat()
        acwr_d = round(atl / ctl, 2) if ctl >= 5.0 else None
        daily_map[d_iso] = {
            "load": round(ld, 1),
            "ctl": round(ctl, 1),
            "atl": round(atl, 1),
            "tsb": round(tsb, 1),
            "acwr": acwr_d,
        }
        if (ref_today - cur_d).days < 42:
            series_42d.append({
                "date": d_iso,
                "load": round(ld, 1),
                "ctl": round(ctl, 1),
                "atl": round(atl, 1),
                "tsb": round(tsb, 1),
            })

    tsb_now = ctl - atl
    d_7ago = ref_today - dt.timedelta(days=7)
    ctl_7ago = ctl_hist.get(d_7ago, 0.0)
    ramp_7d = ctl - ctl_7ago
    acwr = round(atl / ctl, 2) if ctl >= 5.0 else None

    loads_7d = [daily_load.get(ref_today - dt.timedelta(days=k), 0.0) for k in range(7)]
    sum_7d = sum(loads_7d)
    mean_7d = sum_7d / 7.0
    sd_7d = statistics.pstdev(loads_7d)
    if sum_7d <= 0.0:
        monotony = 0.0
    elif sd_7d <= 1e-6:
        monotony = 10.0
    else:
        monotony = round(mean_7d / sd_7d, 2)
    strain = int(round(sum_7d * monotony))

    warnings: list[str] = []
    if ramp_7d > 7.0:
        warnings.append(f"High 7d CTL ramp (+{ramp_7d:.1f}/wk > +7 guardrail)")
    elif ramp_7d > 5.0:
        warnings.append(f"Aggressive 7d CTL ramp (+{ramp_7d:.1f}/wk)")
    if acwr is not None and ctl >= 15.0 and acwr > 1.5:
        warnings.append(f"ACWR {acwr:.2f} > 1.5 injury/overreach zone")
    if monotony > 2.0 and sum_7d >= 150.0:
        warnings.append(f"High Foster Monotony ({monotony:.2f} > 2.0) — add polarization/rest day")

    return {
        "ctl": round(ctl, 1),
        "atl": round(atl, 1),
        "tsb": round(tsb_now, 1),
        "ramp_7d": round(ramp_7d, 1),
        "acwr": acwr,
        "weekly_load_7d": int(round(sum_7d)),
        "monotony": monotony,
        "strain": strain,
        "warnings": warnings,
        "series_42d": series_42d,
        "daily_map": daily_map,
    }


# ---------------------------------------------------------------------------
# 6. Readiness Log (`readiness.md`), Interference (`AMPK/mTORC1`) & Bosquet Taper
# ---------------------------------------------------------------------------

READINESS_HEADER = (
    "| Date | RHR (bpm) | Sleep (h) | RPE (1-10) | Soreness (1-5) | CTL | ATL | TSB | ACWR | Readiness | Notes |\n"
    "|---|---|---|---|---|---|---|---|---|---|---|"
)


def parse_readiness_log(text: str) -> list[dict[str, Any]]:
    """Parse `brain/coach/readiness.md` Markdown table rows (newest first)."""
    rows: list[dict[str, Any]] = []
    if not text:
        return rows
    for raw in text.splitlines():
        s = raw.strip()
        if not s.startswith("|") or s.count("|") < 6:
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", cells[0]):
            continue

        def _num(idx: int, is_int: bool = False) -> float | int | None:
            if idx >= len(cells):
                return None
            v = re.sub(r"[^0-9.\-+]", "", cells[idx].replace(",", "."))
            if not v or v in ("-", "+", "."):
                return None
            try:
                return int(round(float(v))) if is_int else float(v)
            except ValueError:
                return None

        slp_cell = cells[2] if len(cells) > 2 else ""
        m_slp = re.match(r"^\s*(\d+(?:[.,]\d+)?)", slp_cell)
        slp_val = float(m_slp.group(1).replace(",", ".")) if m_slp else None
        m_sq = re.search(r"\(([^)]+)\)", slp_cell)
        sq_val = m_sq.group(1).strip() if m_sq else None
        nt_raw = cells[10].strip() if len(cells) > 10 and cells[10].strip() not in ("—", "-") else ""

        m_hrv = re.search(r"\[hrv:(\d+(?:\.\d+)?)ms\]", nt_raw, re.I)
        m_wt = re.search(r"\[wt:(\d+(?:\.\d+)?)kg\]", nt_raw, re.I)
        m_lp = re.search(r"\[legs:(\d)\]", nt_raw, re.I)
        m_f7 = re.search(r"\[fat7d:(\d)\]", nt_raw, re.I)

        rows.append({
            "date": cells[0],
            "rhr": _num(1, is_int=True),
            "sleep_h": slp_val,
            "sleep_quality": sq_val,
            "rpe": _num(3),
            "soreness": _num(4, is_int=True),
            "ctl": _num(5),
            "atl": _num(6),
            "tsb": _num(7),
            "acwr": _num(8),
            "status": cells[9].strip() if len(cells) > 9 and cells[9].strip() not in ("—", "-") else "",
            "notes": nt_raw,
            "hrv_rmssd": float(m_hrv.group(1)) if m_hrv else None,
            "weight_kg": float(m_wt.group(1)) if m_wt else None,
            "leg_pain": int(m_lp.group(1)) if m_lp else None,
            "fatigue_7d": int(m_f7.group(1)) if m_f7 else None,
        })
    rows.sort(key=lambda r: r["date"], reverse=True)
    return rows


def render_readiness_markdown(
    existing_text: str,
    rows: list[dict[str, Any]],
    today_iso: str,
) -> str:
    """Render `brain/coach/readiness.md` preserving custom header/prose outside the table."""
    sorted_rows = sorted(rows, key=lambda r: r["date"], reverse=True)
    table_lines = [READINESS_HEADER]
    for r in sorted_rows[:180]:
        rhr_s = f"{r['rhr']}" if r.get("rhr") is not None else "—"
        slp_base = f"{r['sleep_h']:.1f}" if r.get("sleep_h") is not None else "—"
        sq_raw = str(r.get("sleep_quality") or "").replace("|", "/").replace("(", "").replace(")", "").strip()
        slp_s = f"{slp_base} ({sq_raw})" if sq_raw else slp_base
        rpe_s = f"{r['rpe']:g}" if r.get("rpe") is not None else "—"
        sor_s = f"{r['soreness']}" if r.get("soreness") is not None else "—"
        ctl_s = f"{r['ctl']:.1f}" if r.get("ctl") is not None else "—"
        atl_s = f"{r['atl']:.1f}" if r.get("atl") is not None else "—"
        tsb_s = f"{r['tsb']:+.1f}" if r.get("tsb") is not None else "—"
        acw_s = f"{r['acwr']:.2f}" if r.get("acwr") is not None else "—"
        st_s = r.get("status") or "—"
        nt_clean = str(r.get("notes") or "").replace("|", "/").replace("\n", " ").strip()
        nt_clean = re.sub(r"\s*\[(?:hrv:[^\]]+|wt:[^\]]+|legs:\d|fat7d:\d)\]", "", nt_clean).strip()
        meta_tags = []
        if r.get("hrv_rmssd") is not None:
            meta_tags.append(f"[hrv:{float(r['hrv_rmssd']):g}ms]")
        if r.get("weight_kg") is not None:
            meta_tags.append(f"[wt:{float(r['weight_kg']):g}kg]")
        if r.get("leg_pain") is not None:
            meta_tags.append(f"[legs:{int(r['leg_pain'])}]")
        if r.get("fatigue_7d") is not None:
            meta_tags.append(f"[fat7d:{int(r['fatigue_7d'])}]")
        nt_parts = [x for x in (" ".join(meta_tags), nt_clean if nt_clean != "—" else "") if x]
        nt_s = " ".join(nt_parts) if nt_parts else "—"
        table_lines.append(
            f"| {r['date']} | {rhr_s} | {slp_s} | {rpe_s} | {sor_s} | {ctl_s} | {atl_s} | {tsb_s} | {acw_s} | {st_s} | {nt_s} |"
        )

    if not existing_text or not existing_text.strip():
        return (
            "---\n"
            "summary: Daily athlete readiness log (morning RHR, sleep, soreness, RPE) and longitudinal CTL/ATL/TSB/ACWR state\n"
            "tags: [sport, log]\n"
            "aliases: [Readiness, Erholung, Ruhepuls, Schlaf, Recovery, Tagesform]\n"
            f"updated: {today_iso}\n"
            "---\n"
            "# Athlete Readiness & Systemic Load Log\n\n"
            f"Stand: {today_iso}. Part of [Sport-Coach Hub](README.md). Updated via "
            "`atlas.py coach note --rhr <bpm> --sleep <h> --soreness <1-5> [--rpe <1-10>] [--text \"...\"]`.\n\n"
            "## Daily Readiness & PMC State\n\n"
            + "\n".join(table_lines)
            + "\n"
        )

    # Update `updated:` in frontmatter and replace existing Markdown table cleanly
    updated_txt = re.sub(r"(?m)^updated:\s*\S+", f"updated: {today_iso}", existing_text, count=1)
    lines = updated_txt.splitlines()
    t_start = None
    t_end = None
    for i, ln in enumerate(lines):
        if ln.strip().startswith("|") and "RHR" in ln and "Sleep" in ln:
            t_start = i
            t_end = i + 1
            while t_end < len(lines) and lines[t_end].strip().startswith("|"):
                t_end += 1
            break
    if t_start is not None and t_end is not None:
        new_lines = lines[:t_start] + table_lines + lines[t_end:]
        return "\n".join(new_lines).rstrip() + "\n"
    return updated_txt.rstrip() + "\n\n## Daily Readiness & PMC State\n\n" + "\n".join(table_lines) + "\n"


def _parse_time_window(sched_str: str) -> tuple[float, float] | None:
    """Parse an explicit `HH:MM–HH:MM` / `HH:MM - HH:MM` training window into `(start_h, end_h)`."""
    m = re.search(r"(\d{1,2}):(\d{2})\s*[–—-]\s*(\d{1,2}):(\d{2})", str(sched_str or ""))
    if not m:
        return None
    s_h = int(m.group(1)) + int(m.group(2)) / 60.0
    e_h = int(m.group(3)) + int(m.group(4)) / 60.0
    if 0.0 <= s_h < 24.0 and 0.0 < e_h <= 24.0 and e_h > s_h:
        return s_h, e_h
    return None


def _time_overlaps_window(time_str: str, win: tuple[float, float]) -> bool:
    """Return True if an explicit `HH:MM` or `HH:MM-HH:MM` time overlaps `(win_start_h, win_end_h)`."""
    raw_t = str(time_str or "").strip()
    if not raw_t:
        return False
    w_s, w_e = win
    m_rng = re.match(r"^(\d{1,2}):(\d{2})\s*[–—-]\s*(\d{1,2}):(\d{2})", raw_t)
    if m_rng:
        t1 = int(m_rng.group(1)) + int(m_rng.group(2)) / 60.0
        t2 = int(m_rng.group(3)) + int(m_rng.group(4)) / 60.0
        if t2 > t1:
            return t1 < w_e and t2 > w_s
    m_pt = re.match(r"^(\d{1,2}):(\d{2})", raw_t)
    if m_pt:
        t0 = int(m_pt.group(1)) + int(m_pt.group(2)) / 60.0
        return w_s <= t0 < w_e
    return False


def evaluate_readiness_and_guardrails(
    readiness_rows: list[dict[str, Any]],
    profile: dict[str, Any],
    pmc: dict[str, Any],
    activities: list[dict[str, Any]],
    cal_items: list[dict[str, Any]] | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Compute `GREEN | AMBER | RED` physiological readiness, training-window overlaps, `AMPK/mTORC1` flags, and Bosquet taper."""
    ref_today = today or dt.date.today()
    today_iso = ref_today.isoformat()
    cutoff_30d = (ref_today - dt.timedelta(days=30)).isoformat()
    cutoff_1d = (ref_today - dt.timedelta(days=1)).isoformat()

    # Readiness TTL: only today (age 0) or yesterday (age 1, decayed) drives subjective readiness;
    # entries >=2 days old expire cleanly so an old bad night never pins the athlete on RED!
    recent_row = next((r for r in (readiness_rows or []) if r["date"] >= cutoff_1d), None)
    row_age_days = 0
    if recent_row:
        try:
            row_age_days = max(0, (ref_today - dt.date.fromisoformat(str(recent_row["date"])[:10])).days)
        except ValueError:
            row_age_days = 0
    rhr_hist = [
        float(r["rhr"])
        for r in (readiness_rows or [])
        if r.get("rhr") is not None and cutoff_30d <= r["date"] < today_iso
    ]
    base_rhr = statistics.median(rhr_hist) if rhr_hist else (float(profile["rhr"]) if profile.get("rhr") else None)

    red_reasons: list[str] = []
    amber_reasons: list[str] = []

    if recent_row:
        target_red = amber_reasons if row_age_days >= 1 else red_reasons
        age_tag = " (yesterday carry-over)" if row_age_days == 1 else ""
        if recent_row.get("rhr") is not None and base_rhr is not None:
            delta_rhr = float(recent_row["rhr"]) - base_rhr
            if delta_rhr >= 7.0:
                target_red.append(f"RHR +{delta_rhr:.0f} bpm vs 30d baseline ({base_rhr:.0f} bpm){age_tag}")
            elif delta_rhr >= 4.0:
                amber_reasons.append(f"RHR +{delta_rhr:.0f} bpm vs 30d ({base_rhr:.0f} bpm){age_tag}")
        if recent_row.get("sleep_h") is not None:
            slp = float(recent_row["sleep_h"])
            if slp < 5.5:
                target_red.append(f"Sleep {slp:.1f}h (<5.5h){age_tag}")
            elif slp < 6.5 and row_age_days == 0:
                amber_reasons.append(f"Sleep {slp:.1f}h")
        if recent_row.get("sleep_quality") and row_age_days == 0:
            sq_low = str(recent_row["sleep_quality"]).strip().lower()
            if sq_low in ("terrible", "awful", "1", "1/5"):
                red_reasons.append(f"Poor sleep quality ({recent_row['sleep_quality']})")
            elif sq_low in ("poor", "bad", "restless", "schlecht", "unruhig", "2", "2/5"):
                amber_reasons.append(f"Sleep quality {recent_row['sleep_quality']}")
        if recent_row.get("soreness") is not None:
            sor = int(recent_row["soreness"])
            if sor >= 5:
                target_red.append(f"Severe soreness ({sor}/5){age_tag}")
            elif sor >= 4 and row_age_days == 0:
                amber_reasons.append(f"Elevated soreness ({sor}/5)")

    tsb = float(pmc.get("tsb") or 0.0)
    if tsb < -30.0:
        red_reasons.append(f"Deep fatigue TSB {tsb:.1f}")
    elif tsb < -20.0:
        amber_reasons.append(f"Accumulated load TSB {tsb:.1f}")

    acwr_val = pmc.get("acwr")
    ctl_val = float(pmc.get("ctl") or 0.0)
    if acwr_val is not None and ctl_val >= 15.0:
        if float(acwr_val) >= 1.75:
            red_reasons.append(f"Extreme ACWR {float(acwr_val):.2f} (>=1.75)")
        elif float(acwr_val) > 1.50:
            amber_reasons.append(f"Elevated ACWR {float(acwr_val):.2f} (>1.50)")

    # Calendar [blocked], training-window overlaps (never readiness reasons!), AMPK/mTORC1 interference & Bosquet taper
    items = cal_items or []
    blocked_today: list[str] = []
    blocked_soon: list[str] = []
    schedule_conflicts: list[str] = []
    goal_a_Nearest: dict[str, Any] | None = None
    planned_workouts: list[dict[str, Any]] = []
    train_win = _parse_time_window(str((profile or {}).get("schedule") or ""))

    for it in items:
        if it.get("status") not in (None, "open", "done"):
            continue
        st_d = it.get("start")
        end_d = it.get("end") or st_d
        if not isinstance(st_d, dt.date):
            continue
        delta = (st_d - ref_today).days
        is_today = st_d <= ref_today <= end_d
        kind = it.get("kind")
        what = str(it.get("what") or "").strip()

        if kind == "blocked" and it.get("status", "open") == "open":
            if is_today:
                blocked_today.append(what)
            elif 0 < delta <= 5:
                blocked_soon.append(f"{st_d.isoformat()} {what}")
        elif kind in ("event", "deadline") and it.get("status", "open") == "open" and is_today:
            t_explicit = str(it.get("time") or "").strip()
            if train_win is not None and t_explicit and _time_overlaps_window(t_explicit, train_win):
                schedule_conflicts.append(f"🕒 Training-window overlap today: {t_explicit} {what}")
        elif kind == "goal" and it.get("status", "open") == "open" and (it.get("subkind") or "A").upper() == "A" and delta >= 0:
            if goal_a_Nearest is None or delta < goal_a_Nearest["days"]:
                goal_a_Nearest = {"date": st_d.isoformat(), "days": delta, "what": what}
        elif kind == "workout" and it.get("status", "open") == "open" and 0 <= delta <= 7:
            planned_workouts.append(it)

    _illness_blocked_rx = re.compile(
        r"(?i)\b(?:krank|sick|fieber|fever|infekt|grippe|flu|covid|verletz\w*|injury|illness|seuche|erk[aä]lt\w*|magen-?darm|operation|op)\b"
    )
    illness_blocked_today = [b for b in blocked_today if _illness_blocked_rx.search(b)]
    if illness_blocked_today:
        red_reasons.append(f"Calendar [blocked] illness/injury today ({illness_blocked_today[0]})")

    phys_red_reasons = list(red_reasons)
    phys_amber_reasons = list(amber_reasons)
    if phys_red_reasons or len(phys_amber_reasons) >= 3:
        phys_status = "RED"
    elif phys_amber_reasons:
        phys_status = "AMBER"
    else:
        phys_status = "GREEN"

    cal_reasons: list[str] = []
    if blocked_today:
        availability = "BLOCKED"
        if not illness_blocked_today:
            cal_reasons.append(f"Calendar [blocked] today — logistical ({blocked_today[0]})")
    elif blocked_soon:
        availability = "LIMITED"
        cal_reasons.append(f"Upcoming [blocked]: {blocked_soon[0]}")
    else:
        availability = "OPEN"

    if phys_status == "RED":
        status = "RED"
    elif blocked_today:
        status = "BLOCKED"
    elif phys_status == "AMBER" or blocked_soon:
        status = "AMBER"
    else:
        status = "GREEN"

    # Concurrent Training Interference (AMPK <-> mTORC1 & eccentric lag)
    guardrails: list[str] = list(schedule_conflicts)
    by_day_planned: dict[dt.date, list[dict[str, Any]]] = {}
    for w in planned_workouts:
        by_day_planned.setdefault(w["start"], []).append(w)

    def _parse_hhmm(t_str: str) -> float | None:
        m = re.match(r"^(\d{1,2}):(\d{2})", str(t_str or "").strip())
        return (int(m.group(1)) + int(m.group(2)) / 60.0) if m else None

    def _is_key_hiit(what_s: str) -> bool:
        low_w = what_s.lower()
        return any(k in low_w for k in ("vo2", "threshold", "schwelle", "z4", "z5", "sweetspot", "sweet spot", "102%", "105%", "110%", "120%", "map"))

    for d_plan, w_list in sorted(by_day_planned.items()):
        sports_day = {(w.get("subkind") or "cycling").lower(): w for w in w_list}
        if "strength" in sports_day and ("cycling" in sports_day or "running" in sports_day):
            end_w = sports_day.get("cycling") or sports_day.get("running")
            t_str = _parse_hhmm(sports_day["strength"].get("time", ""))
            t_end = _parse_hhmm(end_w.get("time", "")) if end_w else None
            if t_str is not None and t_end is not None and abs(t_str - t_end) < 6.0:
                guardrails.append(
                    f"AMPK/mTORC1 interference on {d_plan.isoformat()}: separate endurance & strength by >=6h"
                )
            elif t_str is None or t_end is None:
                guardrails.append(
                    f"Concurrent day {d_plan.isoformat()}: keep >=6h gap between endurance & hypertrophy/strength"
                )
        # Check eccentric/CNS lag 24h before key cycling VO2max/Threshold
        for w in w_list:
            if (w.get("subkind") or "cycling").lower() == "cycling" and _is_key_hiit(w.get("what", "")):
                prev_d = d_plan - dt.timedelta(days=1)
                prev_planned = by_day_planned.get(prev_d, [])
                if any((pw.get("subkind") or "").lower() in ("strength", "running") for pw in prev_planned):
                    guardrails.append(
                        f"Protect {d_plan.isoformat()} key cycling session: avoid heavy lower-body strength / eccentric run <24–48h prior"
                    )

    # Also check yesterday/today completed strength/run before today/tomorrow key cycling
    for a in (activities or [])[:5]:
        if not isinstance(a, dict) or not a.get("date"):
            continue
        try:
            ad = dt.date.fromisoformat(str(a["date"])[:10])
        except ValueError:
            continue
        if (ref_today - ad).days in (0, 1) and str(a.get("sport", "")).lower() in ("strength", "running"):
            for check_d in (ad + dt.timedelta(days=1),):
                for w in by_day_planned.get(check_d, []):
                    if (w.get("subkind") or "cycling").lower() == "cycling" and _is_key_hiit(w.get("what", "")):
                        guardrails.append(
                            f"Recent {a.get('sport')} ({ad.isoformat()}) within 24h of {check_d.isoformat()} key cycling — verify leg freshness"
                        )

    # Bosquet et al. (2007) Exponential Taper Physics
    taper: dict[str, Any] | None = None
    if goal_a_Nearest is not None:
        d_rem = goal_a_Nearest["days"]
        if 0 <= d_rem <= 14:
            # Exponential decay from -41% to -60% volume reduction as race approaches, preserving intensity & frequency
            progress = 1.0 - (d_rem / 14.0)
            vol_red_pct = int(round(41.0 + 19.0 * (progress ** 1.3)))
            taper = {
                "active": True,
                "days_to_goal": d_rem,
                "goal": goal_a_Nearest["what"],
                "date": goal_a_Nearest["date"],
                "volume_reduction_pct": vol_red_pct,
                "target_tsb": "+10 to +25",
            }
            guardrails.append(
                f"Bosquet Taper ACTIVE ({d_rem}d -> [goal:A] {goal_a_Nearest['what']}): reduce volume ~{vol_red_pct}%, preserve intensity & frequency, target TSB +10..+25"
            )
        elif 15 <= d_rem <= 21:
            taper = {
                "active": False,
                "days_to_goal": d_rem,
                "taper_starts_in_days": d_rem - 14,
                "goal": goal_a_Nearest["what"],
                "date": goal_a_Nearest["date"],
            }
            guardrails.append(
                f"Taper starts in {d_rem - 14}d -> [goal:A] {goal_a_Nearest['what']} ({goal_a_Nearest['date']})"
            )

    phys_reasons = phys_red_reasons + phys_amber_reasons
    reasons = phys_reasons + cal_reasons
    return {
        "status": status,
        "physiological_status": phys_status,
        "physiological_reasons": phys_reasons,
        "availability": availability,
        "blocked_today": blocked_today,
        "blocked_soon": blocked_soon,
        "reasons": reasons,
        "baseline_rhr": round(base_rhr, 1) if base_rhr is not None else None,
        "latest": recent_row,
        "schedule_conflicts": schedule_conflicts,
        "guardrails": guardrails,
        "taper": taper,
    }


compute_readiness_and_guardrails = evaluate_readiness_and_guardrails


# ---------------------------------------------------------------------------
# 7. End-to-End Telemetry Builder & Context Formatters (`Simple` vs `Pro`)
# ---------------------------------------------------------------------------

def aggregate_epoch_curves(
    activities: list[dict[str, Any]],
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Compute multi-epoch (`42d`, `90d`, `365d`, `all_time`) Fresh MMP, Fatigued MMP, Durability, Run Splits & yearly buckets."""
    ref_today = today or dt.date.today()
    epochs = (("42d", 42), ("90d", 90), ("365d", 365))
    fresh_ep: dict[str, dict[str, int]] = {lbl: {} for lbl, _ in COACH_DURATIONS}
    fatig_ep: dict[str, dict[str, int]] = {lbl: {} for lbl, _ in COACH_DURATIONS}
    dur_ep: dict[str, dict[str, dict[str, int]]] = {
        tier_k: {lbl: {} for lbl in ("5s", "15s", "1m", "5m", "10m", "20m", "60m")}
        for tier_k, _ in DURABILITY_TIERS
    }
    run_ep: dict[str, dict[str, tuple[float, str]]] = {d: {} for d, _ in RUN_SPLIT_DISTANCES}
    quarterly: dict[str, dict[str, Any]] = {}
    yearly: dict[str, dict[str, Any]] = {}

    for a in activities or []:
        if not isinstance(a, dict) or not a.get("date"):
            continue
        try:
            adate = dt.date.fromisoformat(str(a["date"])[:10])
        except ValueError:
            continue
        age = (ref_today - adate).days
        if age < 0:
            continue

        # Quarterly & yearly trajectory buckets (all available multi-season history)
        q_key = f"{adate.year}-Q{(adate.month - 1) // 3 + 1}"
        y_key = str(adate.year)
        qb = quarterly.setdefault(q_key, {
            "sessions": 0,
            "hours": 0.0,
            "cycling_5s": 0,
            "cycling_5m": 0,
            "cycling_20m": 0,
            "run_1km_spk": None,
            "run_5km_spk": None,
        })
        yb = yearly.setdefault(y_key, {
            "sessions": 0,
            "hours": 0.0,
            "kj": 0,
            "cycling_5s": 0,
            "cycling_5m": 0,
            "cycling_20m": 0,
            "run_1km_spk": None,
            "run_5km_spk": None,
        })
        dur_h_a = float(a.get("duration_min") or 0.0) / 60.0
        qb["sessions"] += 1
        qb["hours"] = round(qb["hours"] + dur_h_a, 1)
        yb["sessions"] += 1
        yb["hours"] = round(yb["hours"] + dur_h_a, 1)
        if is_valid_cycling_power_activity(a):
            yb["kj"] += int(a.get("work_kj") or 0)
        if is_valid_cycling_power_activity(a) and not a.get("locked_for_records"):
            pf_q = a.get("peaks_fresh") or {}
            for k_src, k_dst in (("5s", "cycling_5s"), ("5m", "cycling_5m"), ("20m", "cycling_20m")):
                v_q = pf_q.get(k_src)
                if v_q:
                    iv_q = int(v_q)
                    if iv_q > qb[k_dst]:
                        qb[k_dst] = iv_q
                    if iv_q > yb[k_dst]:
                        yb[k_dst] = iv_q
        bp_q = a.get("best_paces") or {}
        for d_src, d_dst in (("1km", "run_1km_spk"), ("5km", "run_5km_spk")):
            spk_q, _ = _extract_pace_spk(bp_q.get(d_src))
            if spk_q and spk_q > 0:
                if qb[d_dst] is None or spk_q < qb[d_dst]:
                    qb[d_dst] = spk_q
                if yb[d_dst] is None or spk_q < yb[d_dst]:
                    yb[d_dst] = spk_q

        if is_valid_cycling_power_activity(a) and not a.get("locked_for_records"):
            pf = a.get("peaks_fresh") or {}
            p_fat = a.get("peaks_fatigued") or {}
            p_dur = a.get("peaks_durability") or {}

            for dur_lbl, _sec in COACH_DURATIONS:
                val = pf.get(dur_lbl)
                if val:
                    ival = int(val)
                    if ival > fresh_ep[dur_lbl].get("all_time", 0):
                        fresh_ep[dur_lbl]["all_time"] = ival
                    for ep_name, ep_days in epochs:
                        if age <= ep_days and ival > fresh_ep[dur_lbl].get(ep_name, 0):
                            fresh_ep[dur_lbl][ep_name] = ival
                fval = p_fat.get(dur_lbl)
                if fval:
                    ifval = int(fval)
                    if ifval > fatig_ep[dur_lbl].get("all_time", 0):
                        fatig_ep[dur_lbl]["all_time"] = ifval
                    for ep_name, ep_days in epochs:
                        if age <= ep_days and ifval > fatig_ep[dur_lbl].get(ep_name, 0):
                            fatig_ep[dur_lbl][ep_name] = ifval

            for tier_k in dur_ep:
                t_peaks = p_dur.get(tier_k) or {}
                for dur_lbl in dur_ep[tier_k]:
                    t_val = t_peaks.get(dur_lbl)
                    if t_val:
                        it_val = int(t_val)
                        if it_val > dur_ep[tier_k][dur_lbl].get("all_time", 0):
                            dur_ep[tier_k][dur_lbl]["all_time"] = it_val
                        for ep_name, ep_days in epochs:
                            if age <= ep_days and it_val > dur_ep[tier_k][dur_lbl].get(ep_name, 0):
                                dur_ep[tier_k][dur_lbl][ep_name] = it_val

        bp = a.get("best_paces") or {}
        for d_lbl, _dist in RUN_SPLIT_DISTANCES:
            pinfo = bp.get(d_lbl)
            spk, fmt_s = _extract_pace_spk(pinfo)
            if spk and spk > 0:
                cur_all = run_ep[d_lbl].get("all_time")
                if cur_all is None or spk < cur_all[0]:
                    run_ep[d_lbl]["all_time"] = (spk, fmt_s or format_pace(spk))
                for ep_name, ep_days in epochs:
                    cur_best = run_ep[d_lbl].get(ep_name)
                    if age <= ep_days and (cur_best is None or spk < cur_best[0]):
                        run_ep[d_lbl][ep_name] = (spk, fmt_s or format_pace(spk))

    q_sorted = {
        qk: {
            "sessions": qv["sessions"],
            "hours": qv["hours"],
            "cycling": {
                k: qv[src] for k, src in (("5s", "cycling_5s"), ("5m", "cycling_5m"), ("20m", "cycling_20m")) if qv[src]
            },
            "running": {
                k: format_pace(qv[src]) for k, src in (("1km", "run_1km_spk"), ("5km", "run_5km_spk")) if qv[src]
            },
        }
        for qk, qv in sorted(quarterly.items())[-12:]
    }
    y_sorted = {
        yk: {
            "sessions": yv["sessions"],
            "hours": yv["hours"],
            "kj": yv["kj"],
            "cycling": {
                k: yv[src] for k, src in (("5s", "cycling_5s"), ("5m", "cycling_5m"), ("20m", "cycling_20m")) if yv[src]
            },
            "running": {
                k: format_pace(yv[src]) for k, src in (("1km", "run_1km_spk"), ("5km", "run_5km_spk")) if yv[src]
            },
        }
        for yk, yv in sorted(yearly.items())
    }

    return {
        "fresh": fresh_ep,
        "fatigued_1500kj": fatig_ep,
        "durability_tiers": dur_ep,
        "run_splits": run_ep,
        "quarterly": q_sorted,
        "yearly": y_sorted,
    }


def parse_dna_snapshot(dna_text: str) -> dict[str, Any]:
    """Extract structured Athlete/Rider DNA summary & statcard JSON from `brain/coach/dna.md`."""
    if not dna_text or not dna_text.strip():
        return {}
    out: dict[str, Any] = {}
    fm_match = re.match(r"^---\s*\n(.*?)\n---", dna_text, re.S)
    if fm_match:
        fm = fm_match.group(1)
        for key in ("updated", "archetype", "primary_limiter", "confidence"):
            m = re.search(rf"(?im)^{key}\s*:\s*[\"']?(.+?)[\"']?\s*$", fm)
            if m:
                out[key] = m.group(1).strip()

    json_blocks = re.findall(r"```json\s*\n(.*?)\n```", dna_text, re.S | re.I)
    for blk in reversed(json_blocks):
        try:
            data = json.loads(blk)
            if isinstance(data, dict) and ("archetype" in data or "scores" in data or "peak_shape" in data):
                out["statcard"] = data
                if data.get("archetype") and not out.get("archetype"):
                    out["archetype"] = str(data["archetype"])
                if data.get("primary_limiter") and not out.get("primary_limiter"):
                    out["primary_limiter"] = str(data["primary_limiter"])
                if data.get("confidence") and not out.get("confidence"):
                    out["confidence"] = str(data["confidence"])
                break
        except (ValueError, TypeError):
            continue
    return out


def _format_enriched_cycling_effort(act: dict[str, Any], dur_lbl: str, ep: dict[str, Any]) -> str:
    """Format one enriched cycling peak effort into a dense scouting line."""
    hr_s = f", HR {ep['avg_hr']}/{ep['max_hr']}" if ep.get("avg_hr") and ep.get("max_hr") else ""
    lead_s = f", lead-in 10m@{ep['lead_in_w']}W" if ep.get("lead_in_w") is not None else ""
    drift = ep.get("drift_w", 0)
    split_s = f", split {ep.get('first_half_w')}->{ep.get('second_half_w')}W ({drift:+d}W)" if ep.get("first_half_w") else ""
    return (
        f"  - {act.get('date')} '{act.get('name', 'Ride')}' | {dur_lbl}: {ep.get('avg_w')}W "
        f"(began {ep.get('start_s', 0)}s / {ep.get('kj_before', 0)}kJ in{lead_s}, VI {ep.get('vi', 1.0):.2f}{split_s}{hr_s})"
    )


def _format_enriched_running_effort(act: dict[str, Any], d_lbl: str, ep: dict[str, Any]) -> str:
    """Format one enriched running peak effort into a dense scouting line."""
    hr_s = f", HR {ep['avg_hr']}/{ep['max_hr']}" if ep.get("avg_hr") and ep.get("max_hr") else ""
    lead_s = f", lead-in {ep['lead_in_pace']}" if ep.get("lead_in_pace") else ""
    delta = ep.get("split_delta_s", 0.0)
    split_s = f", split {ep.get('first_half_pace')}->{ep.get('second_half_pace')} ({delta:+.1f}s/km)" if ep.get("first_half_pace") else ""
    return (
        f"  - {act.get('date')} '{act.get('name', 'Run')}' | {d_lbl}: {ep.get('fmt')} "
        f"(began {ep.get('km_before', 0):.1f}km in{lead_s}{split_s}{hr_s})"
    )


def build_dna_context_block(
    activities: list[dict[str, Any]],
    telemetry: dict[str, Any],
    dna_snapshot_text: str = "",
    today: dt.date | None = None,
) -> str:
    """Build the two-horizon Athlete/Rider DNA scouting package (All-Time + Quarterly + 10-Week Enriched Window)."""
    ref_today = today or dt.date.today()
    curves = telemetry.get("curves") or {}
    fresh = curves.get("fresh") or {}
    lines: list[str] = ["=== ATHLETE / RIDER DNA SCOUTING CONTEXT ==="]

    # 1. Normalized Power Profile (20m := 1.00)
    p20_90 = (fresh.get("20m") or {}).get("90d")
    p20_365 = (fresh.get("20m") or {}).get("365d")
    ref_20 = p20_90 or p20_365
    if ref_20 and ref_20 > 0:
        norm_parts = []
        for dur in ("5s", "1m", "5m", "20m", "60m"):
            v = (fresh.get(dur) or {}).get("90d") or (fresh.get(dur) or {}).get("365d")
            if v:
                norm_parts.append(f"{dur}={v}W ({v / ref_20:.2f}x)")
        if norm_parts:
            lines.append("Normalized Power Profile (20m := 1.00): " + " | ".join(norm_parts))

    # 2. Quarterly Trajectory
    q_data = curves.get("quarterly") or {}
    if q_data:
        lines.append("\nQuarterly Trajectory:")
        for qk, qv in q_data.items():
            cyc = qv.get("cycling") or {}
            run = qv.get("running") or {}
            c_str = " ".join(f"{k}:{v}W" for k, v in cyc.items())
            r_str = " ".join(f"{k}:{v}" for k, v in run.items())
            bits = [b for b in (f"Cyc[{c_str}]" if c_str else "", f"Run[{r_str}]" if r_str else "") if b]
            lines.append(f"  - {qk}: {qv.get('sessions', 0)} sessions, {qv.get('hours', 0)}h" + (f" | {' | '.join(bits)}" if bits else ""))

    # 3. All-Time Defining Efforts (Enriched)
    valid_acts = [a for a in (activities or []) if isinstance(a, dict) and a.get("date")]
    cyc_enriched: list[tuple[int, dict[str, Any], str, dict[str, Any]]] = []
    run_enriched: list[tuple[float, dict[str, Any], str, dict[str, Any]]] = []
    for a in valid_acts:
        if is_valid_cycling_power_activity(a):
            ep_map = a.get("enriched_peaks") or {}
            for dur_lbl in ("20m", "5m", "3m"):
                ep = ep_map.get(dur_lbl)
                if isinstance(ep, dict) and ep.get("avg_w"):
                    cyc_enriched.append((int(ep["avg_w"]), a, dur_lbl, ep))
        erp_map = a.get("enriched_run_peaks") or {}
        for d_lbl in ("5km", "3km", "1km"):
            erp = erp_map.get(d_lbl)
            if isinstance(erp, dict) and erp.get("sec_per_km"):
                run_enriched.append((float(erp["sec_per_km"]), a, d_lbl, erp))

    if cyc_enriched:
        lines.append("\nAll-Time Defining Cycling Efforts (Enriched):")
        for dur_lbl in ("20m", "5m", "3m"):
            sub = sorted([x for x in cyc_enriched if x[2] == dur_lbl], key=lambda x: x[0], reverse=True)
            fresh_top = [x for x in sub if x[3].get("kj_before", 0) < 1000][:2]
            fatig_top = [x for x in sub if x[3].get("kj_before", 0) >= 1000][:2]
            for _w, act, dl, ep in fresh_top + fatig_top:
                lines.append(_format_enriched_cycling_effort(act, dl, ep))

    if run_enriched:
        lines.append("\nAll-Time Defining Running Efforts (Enriched):")
        for d_lbl in ("5km", "3km", "1km"):
            sub = sorted([x for x in run_enriched if x[2] == d_lbl], key=lambda x: x[0])[:2]
            for _spk, act, dl, ep in sub:
                lines.append(_format_enriched_running_effort(act, dl, ep))

    # 4. 10-Week Detailed Window (70 days)
    cutoff_70d = (ref_today - dt.timedelta(days=70)).isoformat()
    recent_70d = sorted(
        [a for a in valid_acts if str(a.get("date", ""))[:10] >= cutoff_70d],
        key=lambda x: (str(x.get("date", "")), str(x.get("id", ""))),
        reverse=True,
    )
    lines.append(f"\nRecent 10-Week Training Window ({len(recent_70d)} sessions since {cutoff_70d}):")
    for a in recent_70d[:25]:
        bits = [f"{a.get('date')} [{a.get('sport', '?')}] '{a.get('name', 'Session')}' {a.get('duration_min', 0)}m"]
        if a.get("systemic_tss"):
            bits.append(f"TSS {a['systemic_tss']}")
        if is_valid_cycling_power_activity(a):
            if a.get("np_w"):
                bits.append(f"NP {a['np_w']}W")
            if a.get("work_kj"):
                bits.append(f"{a['work_kj']}kJ")
            if a.get("steady_decoupling_pct") is not None:
                bits.append(f"Pw:Hr {a['steady_decoupling_pct']:+.1f}%")
            ep20 = (a.get("enriched_peaks") or {}).get("20m")
            ep5 = (a.get("enriched_peaks") or {}).get("5m")
            if ep20:
                bits.append(f"20m:{ep20['avg_w']}W@{ep20.get('kj_before', 0)}kJ")
            elif ep5:
                bits.append(f"5m:{ep5['avg_w']}W@{ep5.get('kj_before', 0)}kJ")
        elif a.get("best_paces"):
            bp5 = (a.get("best_paces") or {}).get("5km", {}).get("fmt")
            bp1 = (a.get("best_paces") or {}).get("1km", {}).get("fmt")
            if bp5:
                bits.append(f"5k:{bp5}")
            elif bp1:
                bits.append(f"1k:{bp1}")
        fb = a.get("feedback")
        if fb and fb != "pending":
            bits.append(f"fb='{str(fb)[:60]}'")
        lines.append("  - " + " | ".join(bits))

    if dna_snapshot_text and dna_snapshot_text.strip():
        lines.append("\nPrevious DNA Snapshot (brain/coach/dna.md):")
        lines.append(dna_snapshot_text.strip()[:1500])

    return "\n".join(lines)


def build_coach_telemetry(
    profile_text: str,
    activities: list[dict[str, Any]],
    readiness_text: str = "",
    cal_items: list[dict[str, Any]] | None = None,
    strava_connected: bool = False,
    explicit_depth: str | None = None,
    query_text: str = "",
    fallback_ftp: int | None = None,
    fallback_weight: float | None = None,
    today: dt.date | None = None,
    dna_text: str = "",
    playbook_text: str = "",
    macro_info: dict[str, Any] | None = None,
    biometrics_store: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build unified Simple/Standard/Pro + 7-Pillar telemetry snapshot in < 5 ms (0 LLM tokens)."""
    ref_today = today or dt.date.today()
    prof = parse_athlete_profile(profile_text, fallback_ftp=fallback_ftp, fallback_weight=fallback_weight)
    readiness_rows = parse_readiness_log(readiness_text)
    if isinstance(biometrics_store, dict) and biometrics_store.get("days"):
        readiness_rows = health_engine.biometrics_to_readiness_rows(biometrics_store, fallback_rows=readiness_rows)
    depth = resolve_coach_depth(
        explicit_depth=explicit_depth,
        profile_info=prof,
        activities=activities,
        readiness_rows=readiness_rows,
        strava_connected=strava_connected,
        query_text=query_text,
    )

    curves = aggregate_epoch_curves(activities, today=ref_today)
    mmp_90d = {lbl: curves["fresh"][lbl]["90d"] for lbl, _ in COACH_DURATIONS if curves["fresh"][lbl].get("90d")}
    run_90d = {
        d_lbl: {"sec_per_km": curves["run_splits"][d_lbl]["90d"][0], "fmt": curves["run_splits"][d_lbl]["90d"][1]}
        for d_lbl, _ in RUN_SPLIT_DISTANCES
        if curves["run_splits"][d_lbl].get("90d")
    }

    cp_model = solve_cp_w_prime(mmp_90d)
    cs_model = solve_cs_d_prime(run_90d)

    has_cycling_anchor = bool(cp_model["valid"] or prof.get("cp_w") or prof.get("has_explicit_ftp") or mmp_90d)
    eff_cp = (
        cp_model["cp_w"]
        if cp_model["valid"] and cp_model["cp_w"]
        else ((prof.get("cp_w") or prof.get("ftp_w") or 275) if has_cycling_anchor else None)
    )
    eff_wp_j = (
        cp_model["w_prime_j"]
        if cp_model["valid"] and cp_model["w_prime_j"]
        else ((prof["w_prime_kj"] * 1000.0) if (has_cycling_anchor and prof.get("w_prime_kj")) else None)
    )
    eff_cs = (
        cs_model["cs_mps"]
        if cs_model["valid"] and cs_model["cs_mps"]
        else prof.get("cs_mps")
    )

    typology = estimate_fiber_typology(mmp_90d, cp_watts=float(eff_cp) if eff_cp else 0.0)
    metabolic = compute_metabolic_profile(
        mmp_90d,
        cp_watts=float(eff_cp) if (eff_cp and (cp_model["valid"] or prof.get("cp_w") or prof.get("has_explicit_ftp"))) else None,
        w_prime_j=eff_wp_j,
        weight_kg=float(prof.get("weight_kg") or 70.0),
        age=prof.get("age"),
        sex=str(prof.get("sex") or "neutral"),
        hr_max=prof.get("hr_max"),
        rhr=prof.get("rhr"),
        best_paces=run_90d,
    )
    pmc = compute_pmc_metrics(
        activities, profile=prof, cs_mps=eff_cs, cp_watts=float(eff_cp) if eff_cp else None, today=ref_today
    )
    readiness = evaluate_readiness_and_guardrails(
        readiness_rows, prof, pmc, activities, cal_items=cal_items, today=ref_today
    )

    # Summarize durability retention across 90d tiers on 5m MMP
    dur_summary: dict[str, str] = {}
    base_5m = mmp_90d.get("5m")
    if base_5m:
        for tier_k, tier_label in DURABILITY_TIERS:
            f5 = curves["durability_tiers"][tier_k]["5m"].get("90d")
            if f5:
                dur_summary[tier_label] = f"{f5}W ({(f5 / base_5m) * 100.0:.0f}%)"

    sorted_acts = sorted(
        [a for a in (activities or []) if isinstance(a, dict) and a.get("date")],
        key=lambda x: (str(x.get("date", "")), str(x.get("id", ""))),
        reverse=True,
    )
    last_act = sorted_acts[0] if sorted_acts else None
    dna_snap = parse_dna_snapshot(dna_text)

    # 7-Pillar Biophysical Vector + Missing Gate + Autonomy + Socratic Question Radar
    body = pillars_engine.compute_body_composition(prof, readiness_rows, today=ref_today)
    p1 = pillars_engine.compute_pillar1_oxidative(
        p_5min_w=float(base_5m) if base_5m else None,
        w_prime_j=eff_wp_j,
        mass_kg=body.get("mass_kg_7d"),
        ffm_kg=body.get("ffm_kg"),
        kfa_calibrated=bool(body.get("kfa_calibrated")),
    )
    t_alac_best = next((float(a["t_alac_s"]) for a in sorted_acts if a.get("t_alac_s")), 3.0)
    p2 = pillars_engine.compute_pillar2_metabolic_mader(
        curves=curves,
        cp_watts=float(eff_cp) if eff_cp else None,
        vo2max_rel_clean=p1.get("vo2max_rel_clean"),
        body=body,
        t_alac_s=t_alac_best,
        creatine_flag=prof.get("creatine_flag"),
    )
    p3 = pillars_engine.compute_cp_see_and_omnipd(
        mmp_90d,
        cp_model,
        fallback_cp_w=float(eff_cp) if eff_cp else None,
        fallback_w_prime_j=eff_wp_j,
    )
    tau_res = pillars_engine.resolve_individual_tau_w_mult(
        profile=prof,
        activities=sorted_acts,
        cp_watts=float(eff_cp) if eff_cp else None,
        w_prime_j=eff_wp_j,
        creatine_flag=prof.get("creatine_flag"),
        today=ref_today,
    )
    eff_base_tau = float(tau_res["tau_w_mult"])
    tau_fc_50, tau_sc_50 = pillars_engine.chorley_recovery_taus(50.0, tau_mult=eff_base_tau)

    def _attach_tau_fields(target_p3: dict[str, Any]) -> None:
        target_p3["tau_fc_50pct_s"] = round(tau_fc_50, 1)
        target_p3["tau_sc_50pct_s"] = round(tau_sc_50, 1)
        target_p3["tau_w_mult"] = tau_res["tau_w_mult"]
        target_p3["tau_w_source"] = tau_res["source"]
        target_p3["tau_w_date"] = tau_res["date"]
        target_p3["tau_w_age_days"] = tau_res["age_days"]
        target_p3["tau_w_stale"] = bool(tau_res["stale"])
        target_p3["tau_w_reconst_pct"] = tau_res.get("w2_reconst_pct")

    _attach_tau_fields(p3)

    recent_k_leg = next(
        (float(a["run_k_leg_kn_m"]) for a in sorted_acts if str(a.get("sport") or "").lower() == "running" and a.get("run_k_leg_kn_m")),
        None,
    )
    p4 = pillars_engine.compute_pillar4_myotype(
        activities=sorted_acts,
        cp_watts=float(eff_cp) if eff_cp else None,
        mpr_watts=p3.get("mpr_w"),
        vlamax_sprint=p2.get("vlamax_sprint_proxy"),
        mass_kg=body.get("mass_kg_7d"),
        run_k_leg_kn_m=recent_k_leg,
    )
    # Re-evaluate OmniPD decay fallback with Myotype Z-score when no 60m empirical anchor exists
    if p3.get("omni_decay_source") != "empirical_60m" and p4.get("myotype_z_score") is not None:
        p3 = pillars_engine.compute_cp_see_and_omnipd(
            mmp_90d,
            cp_model,
            myotype_z=p4.get("myotype_z_score"),
            fallback_cp_w=float(eff_cp) if eff_cp else None,
            fallback_w_prime_j=eff_wp_j,
        )
        _attach_tau_fields(p3)
    p3_rx = pillars_engine.solve_individual_interval_prescriptions(
        cp_watts=float(eff_cp) if eff_cp else None,
        w_prime_j=eff_wp_j,
        p_5min_w=float(base_5m) if base_5m else None,
        p2_metabolic=p2,
        p4_myotype=p4,
        mass_kg=body.get("mass_kg_7d"),
        creatine_flag=prof.get("creatine_flag"),
        base_tau_w_mult=eff_base_tau,
    )
    p5 = pillars_engine.compute_pillar5_durability_and_tid(
        activities=sorted_acts,
        curves=curves,
        cp_watts=float(eff_cp) if eff_cp else None,
        mass_kg=body.get("mass_kg_7d"),
        hr_max=prof.get("hr_max"),
        today=ref_today,
    )
    # Re-label `durability_5m_90d` with Maximal-Effort Validity so passive Z2 rides are NEVER shown as "69% retention"!
    dur_summary = {}
    if base_5m:
        tv_map = p5.get("tier_5m_validity") or {}
        for tier_k, tier_label in DURABILITY_TIERS:
            f5 = curves["durability_tiers"][tier_k]["5m"].get("90d")
            if f5:
                tv_entry = tv_map.get(tier_k) or {}
                if tv_entry.get("verified_max"):
                    dur_summary[tier_label] = f"{f5}W ({(f5 / base_5m) * 100.0:.0f}% verified)"
                else:
                    dur_summary[tier_label] = f"{f5}W (submax-only, untested)"
    p6 = pillars_engine.compute_pillar6_locomotion_environment(
        profile=prof,
        body=body,
        activities=sorted_acts,
        curves=curves,
        cp_watts=float(eff_cp) if eff_cp else None,
        w_prime_kj=round(eff_wp_j / 1000.0, 1) if eff_wp_j else None,
        readiness_rows=readiness_rows,
        today=ref_today,
    )
    bio_signals = health_engine.evaluate_biometric_signals(
        readiness_rows=readiness_rows,
        profile=prof,
        activities=sorted_acts,
        today=ref_today,
    )
    p7 = pillars_engine.compute_pillar7_and_stage2_readiness(
        readiness_rows=readiness_rows,
        activities=sorted_acts,
        profile=prof,
        base_readiness=readiness,
        cp_watts=float(eff_cp) if eff_cp else None,
        myotype_z=p4.get("myotype_z_score"),
        today=ref_today,
        run_k_leg_kn_m=recent_k_leg,
        biometric_signals=bio_signals,
    )
    readiness["flag_4stage"] = p7["readiness_flag_4stage"]
    readiness["physiological_flag_4stage"] = p7.get("physiological_flag_4stage", p7["readiness_flag_4stage"])
    readiness["today_logged"] = p7["today_logged"]
    readiness["coaching_directive"] = p7["coaching_directive"]
    readiness["illness_alert"] = p7.get("illness_alert", False)
    if p7.get("illness_alert"):
        readiness["status"] = "RED"
        readiness["physiological_status"] = "RED"
        for im in (p7.get("illness_markers") or []):
            if im not in readiness["reasons"]:
                readiness["reasons"].append(f"Illness marker: {im}")

    pb_info = pillars_engine.parse_playbook(playbook_text)
    resp_model = pillars_engine.compute_individual_response_model(sorted_acts, readiness_rows)
    temp_resp = health_engine.compute_temporal_dose_response(sorted_acts, readiness_rows)
    resp_model.update(temp_resp)
    coach_audit = pillars_engine.audit_missing_inputs_and_questions(
        profile=prof,
        body=body,
        pillar2=p2,
        cp_model=cp_model,
        readiness_stage2=p7,
        playbook_info=pb_info,
        activities=sorted_acts,
        cal_items=cal_items or [],
        macro_info=macro_info,
        dna_snapshot=dna_snap,
        pillar5=p5,
        today=ref_today,
        pillar3=p3,
        pillar4=p4,
        effective_w_prime_kj=round(eff_wp_j / 1000.0, 1) if eff_wp_j else None,
        depth=depth,
    )

    return {
        "depth": depth,
        "profile": prof,
        "cp_model": cp_model,
        "cs_model": cs_model,
        "effective_cp_w": eff_cp,
        "effective_w_prime_kj": round(eff_wp_j / 1000.0, 1) if eff_wp_j else None,
        "effective_cs_mps": eff_cs,
        "typology": typology,
        "metabolic": metabolic,
        "pmc": pmc,
        "readiness": readiness,
        "durability_5m_90d": dur_summary,
        "last_activity": last_act,
        "curves": curves,
        "dna_snapshot": dna_snap,
        "seven_pillars": {
            "body": body,
            "pillar1_oxidative": p1,
            "pillar2_metabolic": p2,
            "pillar3_kinetics": p3,
            "pillar3_prescriptions": p3_rx,
            "pillar4_myotype": p4,
            "pillar5_durability": p5,
            "pillar6_locomotion": p6,
            "pillar7_readiness": p7,
        },
        "response_model": resp_model,
        "biometrics_signals": bio_signals,
        "playbook": {"exists": pb_info["exists"], "rules": pb_info["rules"]},
        "coach_audit": coach_audit,
    }


def format_pro_telemetry_block(telemetry: dict[str, Any]) -> str:
    """Format compact 0-token `=== PHYSIOLOGICAL TELEMETRY & LOAD ===` block for `atlas.py coach context`."""
    pmc = telemetry["pmc"]
    rdy = telemetry["readiness"]
    cp_m = telemetry["cp_model"]
    cs_m = telemetry["cs_model"]
    typ = telemetry["typology"]
    met = telemetry["metabolic"]
    bw = float(telemetry["profile"].get("weight_kg") or 70.0)

    acwr_s = f"{pmc['acwr']:.2f}" if pmc.get("acwr") is not None else "n/a"
    lines = [
        "=== PHYSIOLOGICAL TELEMETRY & LOAD ===",
        (
            f"Status: CTL {pmc['ctl']:.1f} | ATL {pmc['atl']:.1f} | TSB {pmc['tsb']:+.1f} | "
            f"Ramp {pmc['ramp_7d']:+.1f}/wk | ACWR {acwr_s} | Monotony {pmc['monotony']:.2f} (Strain {pmc['strain']})"
        ),
    ]

    rdy_detail = ", ".join(rdy["reasons"]) if rdy["reasons"] else "all recovery & calendar markers clear"
    if rdy.get("status") == "BLOCKED" and rdy.get("physiological_status"):
        lines.append(f"Readiness: BLOCKED (Physiology: {rdy['physiological_status']} | {rdy_detail})")
    else:
        lines.append(f"Readiness: {rdy['status']} ({rdy_detail})")

    # Model line (CP/W', CS/D', Typology)
    model_parts: list[str] = []
    if cp_m["valid"] and cp_m["cp_w"]:
        wp_kg = (cp_m["w_prime_kj"] / bw) if cp_m["w_prime_kj"] and bw > 0 else 0.0
        model_parts.append(f"CP {cp_m['cp_w']} W | W' {cp_m['w_prime_kj']} kJ ({wp_kg:.2f} kJ/kg, R²={cp_m['r2']:.3f})")
    elif telemetry.get("effective_cp_w"):
        eff_cp = telemetry.get("effective_cp_w")
        model_parts.append(f"Anchor {eff_cp} W (CP/W' quality gate: {cp_m['quality_flag']})")
    elif not (cs_m["valid"] and cs_m["cs_mps"]):
        model_parts.append(f"Cycling CP/W': uncalibrated ({cp_m['quality_flag']})")
    if cs_m["valid"] and cs_m["cs_mps"]:
        model_parts.append(f"CS {cs_m['cs_pace_fmt']} ({cs_m['cs_mps']:.2f} m/s) | D' {cs_m['d_prime_m']} m")
    if typ.get("typology") and typ["typology"] != "Unknown":
        t_bits = [typ["typology"]]
        if typ.get("p5s_cp"):
            t_bits.append(f"P5s/CP {typ['p5s_cp']}")
        if typ.get("pdc_b") is not None:
            t_bits.append(f"b={typ['pdc_b']}")
        model_parts.append("Typology: " + " (".join([t_bits[0], ", ".join(t_bits[1:]) + ")"]) if len(t_bits) > 1 else f"Typology: {t_bits[0]}")
    if model_parts:
        lines.append("Model (90d): " + " | ".join(model_parts))

    # Metabolic & Durability line
    met_parts: list[str] = []
    if met.get("vo2max_storer"):
        est_tag = " est" if met.get("vo2max_map_estimated") else ""
        met_parts.append(f"VO2max ~{met['vo2max_storer']} ml/kg/min (Storer{est_tag})")
        if met.get("vo2max_uth"):
            met_parts.append(f"Uth HR ~{met['vo2max_uth']}")
        if met.get("running_vdot"):
            met_parts.append(f"VDOT {met['running_vdot']}")
    elif met.get("vo2max_vdot"):
        met_parts.append(f"VO2max (est.) ~{met['vo2max_vdot']} ml/kg/min (Daniels VDOT)")
        if met.get("vo2max_uth"):
            met_parts.append(f"Uth HR ~{met['vo2max_uth']}")
    elif met.get("vo2max_uth"):
        met_parts.append(f"VO2max (est.) ~{met['vo2max_uth']} ml/kg/min (Uth HR)")

    if met.get("glycolytic_band") and met["glycolytic_band"] != "Unknown":
        g_sub = []
        if met.get("cp_map_ratio"):
            g_sub.append(f"CP/MAP {met['cp_map_ratio']}")
        if met.get("p15s_p5m"):
            g_sub.append(f"P15s/P5m {met['p15s_p5m']}")
        met_parts.append(f"Glycolytic Index: {met['glycolytic_band']}" + (f" ({', '.join(g_sub)})" if g_sub else ""))
    p2_sp = (telemetry.get("seven_pillars") or {}).get("pillar2_metabolic") or {}
    if p2_sp.get("fatmax_band_w"):
        fw = p2_sp["fatmax_band_w"]
        lt1_s = f" | LT1 {p2_sp['p_lt1_w']} W" if p2_sp.get("p_lt1_w") else ""
        met_parts.append(f"FatMax {fw[0]}–{fw[1]} W{lt1_s}")
    elif met.get("fatmax_watts"):
        fw = met["fatmax_watts"]
        met_parts.append(f"FatMax {fw[0]}–{fw[1]} W")
    if telemetry.get("durability_5m_90d"):
        d_str = ", ".join(f"{k}: {v}" for k, v in telemetry["durability_5m_90d"].items())
        met_parts.append(f"5m Durability [{d_str}]")
    if met_parts:
        lines.append("Metabolic & Durability: " + " | ".join(met_parts))

    dna = telemetry.get("dna_snapshot") or {}
    if dna.get("archetype") or dna.get("primary_limiter"):
        sc = dna.get("statcard") or {}
        scores = sc.get("scores") or {}
        score_bits = [f"{k}={scores[k]}" for k in ("peak_shape", "freshness", "durability", "trajectory") if k in scores]
        lines.append(
            f"DNA Snapshot ({dna.get('updated') or 'saved'}): Archetype={dna.get('archetype', '?')} | "
            f"Limiter={dna.get('primary_limiter', '?')}"
            + (f" | Scores({', '.join(score_bits)})" if score_bits else "")
        )

    # Last Activity telemetry
    la = telemetry.get("last_activity")
    if la:
        la_valid_power = is_valid_cycling_power_activity(la)
        tss_v, tss_m = compute_activity_load(
            la, profile=telemetry["profile"],
            cs_mps=telemetry.get("effective_cs_mps"),
            cp_watts=float(telemetry["effective_cp_w"]) if telemetry.get("effective_cp_w") else None,
        )
        la_bits = [f"{la.get('date')} '{la.get('name', 'Session')}'", f"{la.get('duration_min', 0)}m", f"{tss_v:.0f} TSS ({tss_m})"]
        if la_valid_power and la.get("w_bal_min_pct") is not None:
            la_bits.append(f"W'bal min {la['w_bal_min_pct']}% ({la.get('matches_burned', 0)} matches)")
        if la_valid_power and la.get("cho_burn_g") is not None:
            la_bits.append(f"CHO ~{la['cho_burn_g']}g (target {la.get('fueling_g_h', 0)}g/h)")
        if la_valid_power and la.get("avg_torque_nm") is not None:
            la_bits.append(f"Torque {la['avg_torque_nm']} Nm (peak {la.get('peak_torque_nm', 0)} Nm, F_opt {la.get('f_opt_rpm', 0)} rpm)")
        if la_valid_power and la.get("decoupling_pct") is not None:
            t_note = f" @ {la['temp_c']}C" + (" [HEAT DRIFT]" if la.get("thermal_drift") else "") if la.get("temp_c") is not None else ""
            la_bits.append(f"Steady Pw:Hr {la['decoupling_pct']:+.1f}%{t_note}")
        elif la.get("thermal_drift"):
            la_bits.append(f"Temp {la.get('temp_c')}C [HEAT DRIFT]")
        if la.get("hypoxia_loss_pct"):
            la_bits.append(f"Alt {la.get('elev_avg_m')}m (-{la['hypoxia_loss_pct']}% Peronnet hypoxia)")
        lines.append("Last Session: " + " | ".join(la_bits))

    all_guards = list(pmc.get("warnings") or []) + list(rdy.get("guardrails") or [])
    if all_guards:
        lines.append("Guardrails: " + "; ".join(all_guards))
    return "\n".join(lines)


def format_simple_context_block(
    mode: str,
    profile_info: dict[str, Any],
    activities: list[dict[str, Any]],
    cal_items: list[dict[str, Any]],
    today: dt.date | None = None,
) -> str:
    """Calm, 100% jargon-free context block for `depth: simple` (casual fitness / habits)."""
    ref_today = today or dt.date.today()
    cutoff_7d = (ref_today - dt.timedelta(days=7)).isoformat()
    cutoff_28d = (ref_today - dt.timedelta(days=28)).isoformat()

    acts_7d = [a for a in (activities or []) if isinstance(a, dict) and str(a.get("date", ""))[:10] >= cutoff_7d]
    acts_28d = [a for a in (activities or []) if isinstance(a, dict) and str(a.get("date", ""))[:10] >= cutoff_28d]

    items = cal_items or []
    done_cal_7d = [
        i for i in items
        if i.get("kind") == "workout" and i.get("status") == "done" and -7 <= i.get("delta", -99) <= 0
    ]
    sessions_7d = max(len(acts_7d), len(done_cal_7d))
    mins_7d = sum(int(a.get("duration_min") or 0) for a in acts_7d)

    lines = [
        f"=== COACH CONTEXT (SIMPLE · mode: {mode}) ===",
        "Style Directive: SIMPLE MODE active. Keep guidance warm, clear, and completely free of sports-science jargon.",
        "  Do NOT mention or ask for power meters, watt zones, threshold numbers, morning pulse, or trainer files.",
        "  Describe sessions simply by duration and natural feel (easy conversational pace, moderate, or brisk).",
        "",
        "1. Routine & Weekly Preferences:",
        f"  - Focus: {profile_info.get('primary_sport') or 'General Fitness & Movement'}",
        f"  - Weekly Target: {profile_info.get('weekly_budget') or '2–3 sessions / week'}",
        f"  - Preferred Window: {profile_info.get('schedule') or 'Flexible'}",
    ]
    for rule in profile_info.get("bio_rules") or []:
        # Strip any technical acronyms if present in template defaults
        if not any(tok in rule.lower() for tok in ("maltodextrin", "vo2max", "threshold", "ftp", "cp", "w'", "ctl", "tsb", "rhr", ".zwo")):
            lines.append(f"  - Note: {rule}")

    lines += [
        "",
        "2. Recent Consistency:",
        f"  - Last 7 days: {sessions_7d} session(s)" + (f" ({mins_7d} min total)" if mins_7d else ""),
        f"  - Last 4 weeks: {len(acts_28d)} logged session(s)",
    ]
    for a in sorted(acts_28d, key=lambda x: str(x.get("date", "")), reverse=True)[:5]:
        fb = a.get("feedback") or ""
        fb_note = f" — feel: {fb}" if fb and fb != "pending" else (" — ask briefly how it felt" if fb == "pending" else "")
        lines.append(f"    * {a.get('date')} · {a.get('sport', 'session')} · {a.get('name', 'Workout')} ({a.get('duration_min', 0)} min){fb_note}")

    goals = [i for i in items if i.get("kind") == "goal" and i.get("delta", -1) >= 0 and i.get("status") == "open"]
    blocked = [
        i for i in items
        if 0 <= i.get("delta", -1) <= 21 and i.get("status") == "open"
        and (i.get("kind") == "blocked" or (i.get("kind") == "event" and i.get("time")))
    ]
    workouts = [i for i in items if -7 <= i.get("delta", -99) <= 14 and i.get("kind") == "workout"]

    lines.append("")
    lines.append("3. Calendar Schedule & Blocked Days (strictly respect unavailable days):")
    if goals:
        for g in goals[:5]:
            lines.append(f"  - Goal: {g['start'].isoformat()} (in {g['delta']}d) — {g['what']}")
    if blocked:
        for b in blocked[:10]:
            span = b["start"].isoformat() if b["start"] == b["end"] else f"{b['start'].isoformat()}..{b['end'].isoformat()}"
            t_s = f" {b['time']}" if b.get("time") else ""
            lines.append(f"  - Unavailable/Busy: {span}{t_s} [{b['kind']}] {b['what']}")
    else:
        lines.append("  - Unavailable/Busy: (none in next 21 days)")

    box_map = {"open": "[ ]", "done": "[x]", "skipped": "[-]"}
    if workouts:
        lines.append("  - Planned / Recent Sessions (-7d .. +14d):")
        for w in workouts:
            t_s = f" {w['time']}" if w.get("time") else ""
            lines.append(f"    {box_map.get(w['status'], '[ ]')} {w['start'].isoformat()}{t_s} [workout:{w.get('subkind') or 'running'}] {w['what']}")
    else:
        lines.append("  - Planned Sessions: (none scheduled yet)")

    return "\n".join(lines)
