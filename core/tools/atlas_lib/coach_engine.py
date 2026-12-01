"""Atlas Adaptive Simple-to-Pro Sports-Science, Physics & Load Engine.

Python 3 standard library only (`math`, `statistics`, `datetime`, `re`, `json`, `os`).
Zero LLM tokens: computes deterministic physiology, biochemistry, biomechanics, and
cross-sport systemic load from 1Hz activity streams, athlete profile, readiness logs,
and calendar constraints.
"""
from __future__ import annotations

import datetime as dt
import hashlib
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
    r"(?im)^(?:weight_kg|weight|gewicht|kfa_pct|kfa|body_fat_pct|body_fat|age|alter|sex|gender|geschlecht|tau_w_mult|working_cp_w|working_w_prime_kj)\s*:\s*\S"
)

# Cryptographic SHA-256 fingerprints of untouched pre-v1.8.2 legacy coach/profile.md templates
# (one-way digests only — zero personal example values stored in repository source).
_LEGACY_SKELETON_ANCHOR_HASHES = frozenset({
    "7eac1c4f601c49357bb45235a248950769aedb47fa02e6d0d85d81b1b5f8887d",  # v0.7.0 – v1.0.x
    "8d6bc9f306cab11187f30031882281d757c470bb46ea2eae0ae948c3bf114c31",  # v1.1.0 – v1.8.1
})
_LEGACY_SKELETON_BODY_HASHES = frozenset({
    "d4fc52f34d0cbbd175825257105c1f24de66f6730dfd6233caf9d06590d62214",  # v0.7.0 – v1.0.x
    "2dee88a46222b21f6084635b7c595e2abf2b1b438f3566859acb1dcc78a6b3fe",  # v1.1.0 – v1.8.1
})
_LEGACY_ANCHOR_KEYS = ("height & weight", "ftp (cycling)", "max hr", "smart-trainer")


def _legacy_profile_anchor_hash(text: str) -> str:
    """Return SHA-256 digest of the canonical 4 biometric/anchor rows in a profile table."""
    rows: list[str] = []
    for raw_line in text.replace("\r\n", "\n").splitlines():
        s = raw_line.strip()
        if s.startswith("|") and s.endswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if len(cells) >= 2:
                k = cells[0].strip("*` ").lower()
                if any(ak in k for ak in _LEGACY_ANCHOR_KEYS):
                    rows.append(f"{k}={cells[1].strip()}")
    if not rows:
        return ""
    return hashlib.sha256("\n".join(rows).encode("utf-8")).hexdigest()


def _legacy_profile_body_hash(text: str) -> str:
    """Return SHA-256 digest of the normalized markdown body (frontmatter & Stand date stripped)."""
    t = text.replace("\r\n", "\n")
    if t.startswith("---\n"):
        end = t.find("\n---\n", 4)
        if end > 0:
            t = t[end + 5:]
    t = re.sub(r"(?m)^Stand:\s*(?:\{\{DATE\}\}|\d{4}-\d{2}-\d{2})\.", "Stand: <DATE>.", t.strip())
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def is_legacy_untouched_skeleton_profile(text: str) -> bool:
    """Return True if profile.md still holds the unedited pre-v1.8.2 template anchor rows."""
    if not text or not text.strip():
        return False
    if _FRONTMATTER_BIO_RX.search(text):
        return False
    return _legacy_profile_anchor_hash(text) in _LEGACY_SKELETON_ANCHOR_HASHES


def is_legacy_full_skeleton_profile(text: str) -> bool:
    """Return True if the entire markdown body matches an unedited pre-v1.8.2 template."""
    if not text or not text.strip():
        return False
    if _FRONTMATTER_BIO_RX.search(text):
        return False
    return _legacy_profile_body_hash(text) in _LEGACY_SKELETON_BODY_HASHES


def neutralize_legacy_skeleton_profile(text: str, clean_template: str | None = None) -> tuple[str, bool]:
    """Neutralize an untouched pre-v1.8.2 legacy coach/profile.md to clean `—` placeholders.

    - Customized profiles (hash mismatch or personal frontmatter keys) are returned unchanged.
    - Exact full-body matches are replaced with `clean_template` (if provided).
    - Partial matches (unedited legacy anchor rows, customized notes elsewhere) neutralize only
      the legacy Section 1/2 table cells while preserving all other user content.
    """
    if not is_legacy_untouched_skeleton_profile(text):
        return text, False
    if clean_template and is_legacy_full_skeleton_profile(text):
        return clean_template, True

    out_lines: list[str] = []
    changed = False
    for raw_line in text.replace("\r\n", "\n").splitlines():
        s = raw_line.strip()
        if s.startswith("|") and s.endswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if len(cells) >= 2:
                k = cells[0].strip("*` ").lower()
                if "height & weight" in k:
                    out_lines.append("| **Height & Weight** | `— cm` · `— kg` | System weight (incl. bike & kit): `— kg` |")
                    changed = True
                    continue
                if "weekly time budget" in k:
                    out_lines.append("| **Weekly Time Budget** | `— h / week` | Soft corridor across Cycling, Running & Strength |")
                    changed = True
                    continue
                if "ftp (cycling)" in k:
                    out_lines.append("| **FTP (Cycling)** | `— W` (`— W/kg`) | Functional Threshold Power |")
                    changed = True
                    continue
                if "vo2max" in k:
                    out_lines.append("| **VO2max (est.)** | `— ml/kg/min` | Storer MAP / Uth HR / Daniels VDOT ceiling |")
                    changed = True
                    continue
                if "max hr" in k:
                    out_lines.append("| **Max HR, LTHR & Resting HR** | `HRmax: — bpm` · `LTHR: — bpm` · `RHR: — bpm` | Autonomic & Banister TRIMP anchors |")
                    changed = True
                    continue
                if "smart-trainer" in k:
                    out_lines.append('| **Smart-Trainer & Head-Unit** | `—` · `.zwo` decimal power factors | Optional: trainer / head-unit model (exact decimal `Power="0.75"` in `.zwo`) |')
                    changed = True
                    continue
                if len(cells) >= 5 and re.fullmatch(r"z[1-6]", k):
                    cells[3] = "`— W`"
                    out_lines.append("| " + " | ".join(cells) + " |")
                    changed = True
                    continue
        out_lines.append(raw_line)
    res = "\n".join(out_lines) + ("\n" if text.endswith("\n") else "")
    return res, changed


def is_untouched_skeleton_profile(text: str) -> bool:
    """Return True if profile.md still matches an unedited template with no personal anchors.

    Detects:
      1. Empty/whitespace profiles or raw `{{DATE}}` templates
      2. Unharvested `COACH_DEFAULT_PROFILE` fallback (`— cm · — kg` + default `275 W`)
      3. Pre-v1.8.2 untouched legacy templates (matched via SHA-256 anchor digest)
      4. Neutralized `skeleton/coach/profile.md` table where >= 2 canonical anchor rows exist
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

    # Pre-v1.8.2 untouched legacy skeleton (cryptographic hash match, zero plaintext leaks)
    if _legacy_profile_anchor_hash(text) in _LEGACY_SKELETON_ANCHOR_HASHES:
        return True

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
        "working_cp_w": None,
        "working_w_prime_kj": None,
        "working_cp_source": None,
        "working_cp_date": None,
        "working_cp_expires": None,
        "working_cp_note": None,
        "auto_accept_field_tests": False,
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
    m_style = re.search(r"(?im)^coach_style\s*:\s*([a-z0-9_-]+)\b", profile_text)
    if m_style:
        info["coach_style"] = m_style.group(1).lower()
    m_acc = re.search(r"(?im)^accountability\s*:\s*([a-z0-9_-]+)\b", profile_text)
    if m_acc:
        info["accountability"] = m_acc.group(1).lower()
    if info["is_skeleton"]:
        # Untouched template (including legacy pre-v1.8.2 templates): never extract placeholder/legacy numbers.
        if info["weight_kg"] is None:
            info["weight_kg"] = 67.0
        return info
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

    # Hybrid Capability Engine working anchor & hardware frontmatter fields (v1.9.0)
    m_wcp = re.search(r"(?im)^working_cp_w\s*:\s*(\d{2,3}(?:[.,]\d+)?)\b", profile_text)
    if m_wcp:
        info["working_cp_w"] = int(round(float(m_wcp.group(1).replace(",", "."))))
        explicit_fields.add("working_cp_w")
    m_wwp = re.search(r"(?im)^working_w_prime_kj\s*:\s*(\d{1,2}(?:[.,]\d+)?)\b", profile_text)
    if m_wwp:
        info["working_w_prime_kj"] = round(float(m_wwp.group(1).replace(",", ".")), 1)
        explicit_fields.add("working_w_prime_kj")
    m_wsrc = re.search(r"(?im)^working_cp_source\s*:\s*[\"']?([a-z0-9_.\-]+)[\"']?\s*$", profile_text)
    if m_wsrc:
        info["working_cp_source"] = m_wsrc.group(1).strip()
    m_wdt = re.search(r"(?im)^working_cp_date\s*:\s*[\"']?(\d{4}-\d{2}-\d{2})[\"']?\s*$", profile_text)
    if m_wdt:
        info["working_cp_date"] = m_wdt.group(1)
    m_wexp = re.search(r"(?im)^working_cp_expires\s*:\s*[\"']?(\d{4}-\d{2}-\d{2})[\"']?\s*$", profile_text)
    if m_wexp:
        info["working_cp_expires"] = m_wexp.group(1)
    m_wnote = re.search(r"(?im)^working_cp_note\s*:\s*[\"']?(.+?)[\"']?\s*$", profile_text)
    if m_wnote:
        val_n = m_wnote.group(1).strip()
        if val_n and val_n not in ("—", "-", "null", "None"):
            info["working_cp_note"] = val_n
    m_aaft = re.search(r"(?im)^auto_accept_field_tests\s*:\s*(true|false|yes|no|ja|nein|1|0)\b", profile_text)
    if m_aaft:
        info["auto_accept_field_tests"] = m_aaft.group(1).lower() in ("true", "yes", "ja", "1")
    m_ioff = re.search(r"(?im)^indoor_cp_offset_w\s*:\s*([+-]?\d{1,2})\b", profile_text)
    if m_ioff:
        info["indoor_cp_offset_w"] = int(m_ioff.group(1))
        explicit_fields.add("indoor_cp_offset_w")
    m_cda_fm = re.search(r"(?im)^cda_drops\s*:\s*(0[.,]\d{2,4})\b", profile_text)
    if m_cda_fm:
        info["cda_drops"] = float(m_cda_fm.group(1).replace(",", "."))
        explicit_fields.add("cda_drops")
    m_bw_fm = re.search(r"(?im)^bike_weight_kg\s*:\s*(\d{1,2}(?:[.,]\d+)?)\b", profile_text)
    if m_bw_fm:
        info["bike_weight_kg"] = float(m_bw_fm.group(1).replace(",", "."))
        explicit_fields.add("bike_weight_kg")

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

        elif "working" in k_low and ("cp" in k_low or "anchor" in k_low or "ftp" in k_low):
            m_wcp_t = re.search(r"(?:cp\s*[:=]?\s*)?(\d{2,3})\s*w\b", v_low)
            if m_wcp_t and info["working_cp_w"] is None:
                info["working_cp_w"] = int(m_wcp_t.group(1))
                explicit_fields.add("working_cp_w")
            m_wwp_t = re.search(r"(\d{1,2}(?:[.,]\d+)?)\s*kj\b", v_low)
            if m_wwp_t and info["working_w_prime_kj"] is None:
                info["working_w_prime_kj"] = float(m_wwp_t.group(1).replace(",", "."))
                explicit_fields.add("working_w_prime_kj")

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


def solve_cp_w_prime(
    mmp_dict: dict[str, int | float],
    provenance: dict[str, dict[str, Any]] | None = None,
    hr_max: int | float | None = None,
) -> dict[str, Any]:
    """2-parameter Monod & Scherrer linear Work-Time `CP/W'` solver (`W(t) = CP * t + W'`).

    Prefers the canonical 7-Pillar severe-domain core (`2–15 min`, i.e. `3m/5m/8m/10m/12m`)
    and uses `20m` only as a flagged fallback (`used_20m_fallback=True`) when `12m` is absent.

    Quality gating:
      - >= 1 short anchor in [180s, 300s) (i.e. < 5m, such as 3m)
      - >= 1 long anchor in [720s, 1200s] (i.e. >= 12m, such as 12m or 20m fallback)
      - R^2 >= 0.98
      - SEE_CP <= 5.0 % and SEE_W' <= 10.0 % (when >= 3 anchors)
      - Physiological monotonicity: P_short > P_long * 1.05 and W' in [2.0, 55.0] kJ
      - Deadlock-free authenticity gate when `provenance` is supplied:
        requires >= 2 anchors with authenticity >= 0.55 AND >= 1 anchor >= 0.70
        (including self-consistent curve-signature upgrade for HR-free paced field tests),
        otherwise `valid=False, quality_flag="submaximal_efforts_only"`.
    """
    all_points: list[tuple[int, float, str]] = []
    for lbl, val in (mmp_dict or {}).items():
        if not val or val <= 0:
            continue
        sec = DURATION_SECONDS.get(str(lbl))
        if sec is None and str(lbl).isdigit():
            sec = int(lbl)
        if sec is not None and 180 <= sec <= 1200:
            all_points.append((sec, float(val), str(lbl)))
    all_points.sort(key=lambda x: x[0])

    def _fit_subset(pts: list[tuple[int, float, str]]) -> tuple[float, float, float, float | None, float | None]:
        t_arr = [float(p[0]) for p in pts]
        w_arr = [float(p[0]) * p[1] for p in pts]
        c_v, wp_v, r2_v = _ols_linear(t_arr, w_arr)
        s_cp: float | None = None
        s_wp: float | None = None
        if len(pts) >= 3 and c_v > 0 and wp_v > 0:
            n_p = len(pts)
            mx_v = sum(t_arr) / n_p
            sxx_v = sum((t - mx_v) ** 2 for t in t_arr)
            sse_v = sum((wk - (c_v * t + wp_v)) ** 2 for t, wk in zip(t_arr, w_arr))
            s2_v = sse_v / max(1, n_p - 2)
            if sxx_v > 1e-9:
                s_cp = round((math.sqrt(max(0.0, s2_v / sxx_v)) / c_v) * 100.0, 2)
                s_wp = round((math.sqrt(max(0.0, s2_v * (1.0 / n_p + (mx_v ** 2) / sxx_v))) / wp_v) * 100.0, 2)
        return c_v, wp_v, r2_v, s_cp, s_wp

    core_pts = [p for p in all_points if 180 <= p[0] <= 900]
    core_has_short = any(180 <= s < 300 for s, _, _ in core_pts)
    core_has_long = any(720 <= s <= 900 for s, _, _ in core_pts)
    if core_has_short and core_has_long and len(core_pts) >= 2:
        points = core_pts
        used_20m_fallback = False
        # If multi-ride 3m..12m core has slight geometric SEE inflation (e.g. SEE_W' > 10% on tight x-span),
        # allow a consistent 20m anchor fallback ONLY if it does not drag CP down (> -5%) and achieves R^2 >= 0.99 & SEE gate!
        if len(all_points) > len(core_pts):
            c_core, _wp_c, r2_c, sc_c, sw_c = _fit_subset(core_pts)
            core_see_bad = (sc_c is not None and sc_c > 5.0) or (sw_c is not None and sw_c > 10.0)
            if core_see_bad and r2_c >= 0.98:
                c_all, _wp_a, r2_a, sc_a, sw_a = _fit_subset(all_points)
                all_see_ok = (sc_a is None or sc_a <= 5.0) and (sw_a is None or sw_a <= 10.0)
                if r2_a >= 0.99 and all_see_ok and c_core > 0 and c_all >= c_core * 0.95:
                    points = all_points
                    used_20m_fallback = True
    else:
        points = all_points
        used_20m_fallback = any(s > 900 for s, _, _ in points)

    has_short = any(180 <= s < 300 for s, _, _ in points)
    has_long = any(720 <= s <= 1200 for s, _, _ in points)
    if len(points) < 2:
        return {
            "valid": False,
            "cp_w": None,
            "w_prime_j": None,
            "w_prime_kj": None,
            "r2": 0.0,
            "see_cp_pct": None,
            "see_wp_pct": None,
            "used_20m_fallback": used_20m_fallback,
            "authenticity_ok": False if provenance is not None else True,
            "anchors": [p[2] for p in points],
            "quality_flag": "insufficient anchors in 3m–20m window (need >=1 <5m and >=1 >=12m)",
        }

    cp, w_prime, r2, see_cp_pct, see_wp_pct = _fit_subset(points)

    p_short = points[0][1]
    p_long = points[-1][1]
    reasons: list[str] = []
    if not has_short:
        reasons.append("missing <5m maximal anchor (e.g. 3m)")
    if not has_long:
        reasons.append("missing >=12m maximal anchor (e.g. 12m/20m)")
    if r2 < 0.98:
        reasons.append(f"R^2={r2:.3f} < 0.98 (uneven effort across durations)")
    if see_cp_pct is not None and see_cp_pct > 5.0:
        reasons.append(f"SEE_CP={see_cp_pct:.1f}% > 5.0%")
    if see_wp_pct is not None and see_wp_pct > 10.0:
        reasons.append(f"SEE_W'={see_wp_pct:.1f}% > 10.0%")
    if cp <= 50 or w_prime < 2000.0 or p_short <= p_long * 1.05:
        reasons.append("non-maximal flat curve (need true all-out short & long efforts)")
    if w_prime > 55000.0 or (p_long > 0 and cp < 0.62 * p_long):
        reasons.append("unpaced submaximal long anchor skewed 2-parameter slope (W' > 55 kJ or CP << P_long)")

    # Deadlock-free authenticity gate (always evaluated when provenance is supplied)
    authenticity_ok = True
    if provenance is not None:
        eff_auths: list[float] = []
        sig_paced_cnt = 0
        hr_max_f = float(hr_max) if (hr_max and float(hr_max) >= 140.0) else None
        has_contradictory_submax = False
        for sec_p, w_p, lbl_p in points:
            pe_p = provenance.get(lbl_p) or {}
            a_val = float(pe_p.get("authenticity") or 0.0)
            eff_auths.append(a_val)
            # Check for explicit contradictory submaximal HR or RPE
            p_max_hr = pe_p.get("max_hr")
            p_rpe = pe_p.get("rpe")
            if hr_max_f and p_max_hr and float(p_max_hr) < 0.85 * hr_max_f:
                has_contradictory_submax = True
            if p_rpe is not None and float(p_rpe) <= 6.0:
                has_contradictory_submax = True
            # Self-consistent paced effort signature against candidate (cp, w_prime)
            p_vi = pe_p.get("vi")
            p_drift = pe_p.get("split_drift_pct")
            p_lead_ratio = pe_p.get("lead_in_ratio")
            p_fresh = bool(pe_p.get("fresh_start"))
            cand_w_dep = (w_p - cp) * sec_p
            if (
                p_vi is not None and float(p_vi) <= 1.05
                and (p_drift is None or float(p_drift) <= 8.0)
                and cand_w_dep >= 0.80 * w_prime
                and (p_fresh or (p_lead_ratio is not None and float(p_lead_ratio) >= 1.20) or bool(pe_p.get("field_test_bypass")))
            ):
                sig_paced_cnt += 1

        # Self-consistent curve signature upgrade (HR-free & peak-free honest detrained field test!)
        if (
            not has_contradictory_submax
            and len(points) >= 3
            and r2 >= 0.99
            and (see_cp_pct is not None and see_cp_pct <= 4.0)
            and (see_wp_pct is not None and see_wp_pct <= 8.0)
            and w_prime >= 8000.0
            and p_short >= cp * 1.15
            and sig_paced_cnt >= 2
        ):
            eff_auths = [max(a, 0.72) for a in eff_auths]

        n_ge_55 = sum(1 for a in eff_auths if a >= 0.55)
        has_ge_70 = any(a >= 0.70 for a in eff_auths)
        if not (n_ge_55 >= 2 and has_ge_70):
            authenticity_ok = False
            reasons.append("submaximal_efforts_only")

    valid = len(reasons) == 0
    return {
        "valid": valid,
        "cp_w": int(round(cp)) if cp > 0 else None,
        "w_prime_j": int(round(w_prime)) if w_prime > 0 else None,
        "w_prime_kj": round(w_prime / 1000.0, 1) if w_prime > 0 else None,
        "r2": round(r2, 4),
        "see_cp_pct": see_cp_pct,
        "see_wp_pct": see_wp_pct,
        "used_20m_fallback": used_20m_fallback,
        "authenticity_ok": authenticity_ok,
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
    hr_max: int | float | None = None,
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
        out["spike_count"] = int(spike_meta.get("spike_count") or 0)
        out["locked_for_records"] = bool(spike_meta.get("locked_for_records"))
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

        # Enriched Rider DNA key peaks (0 LLM tokens, cached in activities.json; includes 12m for 7-Pillar CP core)
        e_peaks: dict[str, Any] = {}
        for ep_lbl, ep_sec in (("3m", 180), ("5m", 300), ("12m", 720), ("20m", 1200)):
            ep_data = enrich_cycling_peak(watts, hr if len(hr) == n else [], ep_sec)
            if ep_data:
                e_peaks[ep_lbl] = ep_data
        if e_peaks:
            out["enriched_peaks"] = e_peaks

        # Standardized LSCT warmup detector (6m@60% -> 6m@80% -> 3m@90% HRmax + 60s HRR)
        eff_hm = hr_max or streams.get("hr_max")
        if eff_hm and len(hr) == n:
            lsct_res = pillars_engine.detect_lsct_warmup(watts, hr, eff_hm)
            if lsct_res:
                out["lsct"] = lsct_res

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


_LOWER_BODY_STRENGTH_RX = re.compile(
    r"(?i)\b(?:squat\w*|kniebeug\w*|deadlift\w*|kreuzheb\w*|rdl|bulgarian|split\s*squat|lunge\w*|ausfallschritt\w*|"
    r"leg\s*press|beinpress\w*|hip\s*thrust|leg\s*curl|leg\s*ext\w*|bein\w*|lower\s*body|unterk[öo]rper|uk\b|"
    r"calf|waden|step-?up|box\s*jump|plyo\w*|full\s*body|ganzk[öo]rper|gk\b)\b"
)
_UPPER_CORE_STRENGTH_RX = re.compile(
    r"(?i)\b(?:upper\s*body|oberk[öo]rper|ok\b|push|pull|bench|bankdr[üu]ck\w*|dip\w*|pull-?up|klimmz[üu]g\w*|"
    r"chin-?up|row\w*|ruder\w*|ohp|overhead\s*press|shoulder\w*|delts?|deltoid\w*|seitheben|bizeps|trizeps|biceps|triceps|"
    r"chest|brust|back|r[üu]cken|arm\w*|core|abs|bauch|plank\w*|rumpf|mobil\w*|stabi\w*)\b"
)
_SET_E1RM_RX = re.compile(
    r"(?i)(?:([A-Za-zÄÖÜäöüß][A-Za-zÄÖÜäöüß0-9 /\-]{1,28})\s*[:\-]\s*)?"
    r"(?:(?:\d+\s*[x×]\s*)?(\d{1,2})\s*(?:reps?|wdh)?\s*@\s*(\d{2,3}(?:[.,]\d+)?)\s*kg|"
    r"(\d{2,3}(?:[.,]\d+)?)\s*kg\s*[x×]\s*(\d{1,2}))"
)


def classify_strength_session(
    text: str = "",
    exercises: list[dict[str, Any]] | list[str] | None = None,
) -> dict[str, Any]:
    """Classify strength workout into `lower | upper | full | core | unknown`, `lower_body_heavy_flag`, and Epley `e1RM`."""
    parts: list[str] = [str(text or "")]
    e1rm_by_lift: dict[str, float] = {}

    for ex in exercises or []:
        if isinstance(ex, str):
            parts.append(ex)
        elif isinstance(ex, dict):
            ex_name = str(ex.get("name") or ex.get("exercise") or ex.get("lift") or "").strip()
            if ex_name:
                parts.append(ex_name)
            if ex.get("muscle_group"):
                parts.append(str(ex["muscle_group"]))
            # Extract Epley e1RM = weight * (1 + reps / 30) from structured sets or top-level weight/reps
            sets_list = ex.get("sets") if isinstance(ex.get("sets"), list) else [ex]
            for st in sets_list:
                if not isinstance(st, dict):
                    continue
                wt = st.get("weight_kg") if st.get("weight_kg") is not None else st.get("weight")
                rp = st.get("reps")
                try:
                    wt_f = float(wt)
                    rp_i = int(rp)
                except (TypeError, ValueError):
                    continue
                if wt_f > 0 and 1 <= rp_i <= 20:
                    est = round(wt_f * (1.0 + rp_i / 30.0), 1)
                    key = ex_name or "lift"
                    if est > e1rm_by_lift.get(key, 0.0):
                        e1rm_by_lift[key] = est

    blob = " ".join(p for p in parts if p).strip()
    for m in _SET_E1RM_RX.finditer(blob):
        lift_nm = (m.group(1) or "lift").strip(" -:,")
        if m.group(2) and m.group(3):
            rp_i = int(m.group(2))
            wt_f = float(m.group(3).replace(",", "."))
        else:
            wt_f = float(m.group(4).replace(",", "."))
            rp_i = int(m.group(5))
        if wt_f > 0 and 1 <= rp_i <= 20:
            est = round(wt_f * (1.0 + rp_i / 30.0), 1)
            if est > e1rm_by_lift.get(lift_nm, 0.0):
                e1rm_by_lift[lift_nm] = est

    has_lower = bool(_LOWER_BODY_STRENGTH_RX.search(blob))
    has_upper = bool(_UPPER_CORE_STRENGTH_RX.search(blob))
    is_full = bool(re.search(r"(?i)\b(?:full\s*body|ganzk[öo]rper|gk)\b", blob))
    is_core_only = bool(re.search(r"(?i)\b(?:core|abs|bauch|plank|rumpf|stabi|mobil)\b", blob)) and not has_lower and not re.search(
        r"(?i)\b(?:bench|bankdr|pull-?up|klimmz|dip|row|ruder|ohp|push|pull|upper|oberk)\b", blob
    )

    if is_full or (has_lower and has_upper):
        split = "full"
        lower_heavy = True
    elif has_lower:
        split = "lower"
        lower_heavy = True
    elif is_core_only:
        split = "core"
        lower_heavy = False
    elif has_upper:
        split = "upper"
        lower_heavy = False
    else:
        split = "unknown"
        # Unlabeled generic strength defaults conservative True (preserves legacy guardrail) unless explicitly upper/core
        lower_heavy = True

    return {
        "split": split,
        "lower_body_heavy_flag": lower_heavy,
        "e1rm_by_lift": e1rm_by_lift,
    }


def compute_strength_e1rm_trends(
    activities: list[dict[str, Any]],
    strength_logs: list[dict[str, Any]] | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Summarize 14d Lower vs Upper/Core strength split and per-lift Epley `e1RM` trends."""
    ref_today = today or dt.date.today()
    cutoff_14d = (ref_today - dt.timedelta(days=14)).isoformat()
    lower_14d = 0
    upper_14d = 0
    lift_series: dict[str, list[tuple[str, float]]] = {}

    sources = [a for a in (activities or []) if isinstance(a, dict) and str(a.get("sport") or "").lower() == "strength"]
    for sl in strength_logs or []:
        if isinstance(sl, dict):
            sources.append(sl)

    for s in sources:
        d_iso = str(s.get("date") or "")[:10]
        text_blob = " ".join(str(s.get(k) or "") for k in ("name", "title", "feedback", "notes", "split"))
        cls = classify_strength_session(text_blob, exercises=s.get("exercises"))
        if d_iso and d_iso >= cutoff_14d:
            if cls["lower_body_heavy_flag"]:
                lower_14d += 1
            else:
                upper_14d += 1
        for lift_k, e1 in cls["e1rm_by_lift"].items():
            if d_iso:
                lift_series.setdefault(lift_k, []).append((d_iso, e1))

    trends: dict[str, dict[str, Any]] = {}
    for lift_k, pts in lift_series.items():
        pts.sort(key=lambda x: x[0])
        latest_d, latest_v = pts[-1]
        delta = round(latest_v - pts[0][1], 1) if len(pts) >= 2 else 0.0
        trends[lift_k] = {
            "latest_e1rm_kg": latest_v,
            "latest_date": latest_d,
            "delta_kg": delta,
            "sessions": len(pts),
        }

    return {
        "lower_body_sessions_14d": lower_14d,
        "upper_core_sessions_14d": upper_14d,
        "e1rm_trends": trends,
    }


def _strength_is_lower_heavy(item: dict[str, Any], is_activity: bool = False) -> bool:
    if item.get("lower_body_heavy_flag") is not None:
        return bool(item["lower_body_heavy_flag"])
    if is_activity:
        blob = " ".join(str(item.get(k) or "") for k in ("name", "feedback", "notes", "split"))
    else:
        blob = str(item.get("what") or "")
    return bool(classify_strength_session(blob, exercises=item.get("exercises"))["lower_body_heavy_flag"])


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
        # Check eccentric/CNS lag 24h before key cycling VO2max/Threshold (upper-body/core strength excluded!)
        for w in w_list:
            if (w.get("subkind") or "cycling").lower() == "cycling" and _is_key_hiit(w.get("what", "")):
                prev_d = d_plan - dt.timedelta(days=1)
                prev_planned = by_day_planned.get(prev_d, [])
                has_leg_interf = any(
                    ((pw.get("subkind") or "").lower() == "running")
                    or ((pw.get("subkind") or "").lower() == "strength" and _strength_is_lower_heavy(pw, is_activity=False))
                    for pw in prev_planned
                )
                if has_leg_interf:
                    guardrails.append(
                        f"Protect {d_plan.isoformat()} key cycling session: avoid heavy lower-body strength / eccentric run <24–48h prior"
                    )

    # Also check yesterday/today completed lower-body strength/run before today/tomorrow key cycling
    for a in (activities or [])[:5]:
        if not isinstance(a, dict) or not a.get("date"):
            continue
        try:
            ad = dt.date.fromisoformat(str(a["date"])[:10])
        except ValueError:
            continue
        sp_a = str(a.get("sport", "")).lower()
        is_leg_act = (sp_a == "running") or (sp_a == "strength" and _strength_is_lower_heavy(a, is_activity=True))
        if (ref_today - ad).days in (0, 1) and is_leg_act:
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

_FIELD_TEST_TITLE_RX = re.compile(
    r"(?i)\b(?:field[- ]?test|cp[- ]?test|ftp[- ]?test|all[- ]?out|time[- ]?trial|tt|ramp[- ]?test|"
    r"race|rennen|krit|criterium|kom|qom|unit\s*[12][ab]?|test\s*(?:3m|5m|12m|20m))\b"
)
_INDOOR_TITLE_RX = re.compile(r"(?i)\b(?:zwift|indoor|rouvy|trainerroad|mywhoosh|kickr|wahoo|tacx|rolle|erg)\b")
_ILLNESS_TEXT_RX = re.compile(
    r"(?i)(?:\[sick\]|\b(?:krank|sick|fieber|fever|infekt\w*|grippe|flu|covid|verletz\w*|injury|illness|"
    r"erk[aä]lt\w*|magen-?darm|antibiot\w*|seuche|auskurier\w*|operation)\b)"
)


def _activity_is_indoor(act: dict[str, Any]) -> bool:
    if act.get("indoor") is True or act.get("trainer") is True:
        return True
    if act.get("indoor") is False and act.get("trainer") is False:
        return False
    return bool(_INDOOR_TITLE_RX.search(str(act.get("name") or "")))


def _extract_activity_rpe(act: dict[str, Any]) -> float | None:
    if act.get("rpe") is not None:
        try:
            return float(act["rpe"])
        except (TypeError, ValueError):
            pass
    fb = str(act.get("feedback") or "")
    if fb:
        m = re.search(r"\brpe\s*[:=]?\s*(\d{1,2}(?:[.,]\d)?)", fb, re.I)
        if m:
            try:
                return float(m.group(1).replace(",", "."))
            except ValueError:
                pass
    return None


def _score_peak_provenance(
    act: dict[str, Any],
    dur_lbl: str,
    w_val: int,
    age_days: int,
    best_365d_w: int = 0,
    hr_max: float | None = None,
    field_test_dates: set[str] | None = None,
) -> dict[str, Any]:
    """Compute deadlock-free authenticity score & provenance metadata for a single peak effort."""
    dur_sec = DURATION_SECONDS.get(dur_lbl, 0)
    d_iso = str(act.get("date") or "")[:10]
    nm_raw = str(act.get("name") or "")
    is_indoor = _activity_is_indoor(act)
    ep = (act.get("enriched_peaks") or {}).get(dur_lbl)
    ep = ep if isinstance(ep, dict) else {}

    ride_avg_w = float(act.get("avg_w") or 0.0)
    ride_np_w = float(act.get("np_w") or 0.0)
    vi_seg = ep.get("vi")
    vi_val = float(vi_seg) if vi_seg is not None else (round(ride_np_w / ride_avg_w, 2) if (ride_np_w > 0 and ride_avg_w > 0) else None)
    kj_before = ep.get("kj_before")
    split_drift_pct: float | None = None
    if ep.get("drift_w") is not None and ep.get("avg_w") and float(ep["avg_w"]) > 0:
        split_drift_pct = round(abs(float(ep["drift_w"])) / float(ep["avg_w"]) * 100.0, 1)
    lead_in_ratio: float | None = None
    if ep.get("lead_in_w") is not None and float(ep["lead_in_w"]) >= 50.0 and ep.get("avg_w"):
        lead_in_ratio = round(float(ep["avg_w"]) / float(ep["lead_in_w"]), 2)
    fresh_start = bool(ep and ep.get("start_s") is not None and int(ep["start_s"]) <= 900)

    eff_avg_hr = ep.get("avg_hr") or act.get("avg_hr") or act.get("intraday_avg_hr")
    eff_max_hr = ep.get("max_hr") or act.get("max_hr") or act.get("intraday_max_hr")
    rpe = _extract_activity_rpe(act)
    w_bal_min = act.get("w_bal_min_pct")
    if_val = float(act.get("if") or 0.0)

    # Deadlock-free Field-Test / Race / Planned-Test bypass (`auth_floor = 0.85`)
    wt_str = str(act.get("workout_type") or "").strip().lower()
    field_test_bypass = bool(
        act.get("maximal_effort") is True
        or wt_str in ("1", "11", "race")
        or _FIELD_TEST_TITLE_RX.search(nm_raw)
        or (field_test_dates and d_iso in field_test_dates)
    )

    score = 0.0
    has_effort_indicator = False
    explicit_submax = False

    # 1. Physiological HR signal (for >= 3m durations; sprints lag HR)
    if dur_sec >= 180 and hr_max and hr_max >= 140.0:
        if eff_max_hr is not None and float(eff_max_hr) > 60.0:
            hr_frac = float(eff_max_hr) / hr_max
            if hr_frac >= 0.93:
                score += 0.45
                has_effort_indicator = True
            elif hr_frac >= 0.89:
                score += 0.30
                has_effort_indicator = True
            elif hr_frac >= 0.85:
                score += 0.12
                has_effort_indicator = True
            elif hr_frac < 0.82:
                score -= 0.20
                explicit_submax = True
        elif eff_avg_hr is not None and float(eff_avg_hr) > 60.0:
            hr_frac = float(eff_avg_hr) / hr_max
            if hr_frac >= 0.88:
                score += 0.35
                has_effort_indicator = True
            elif hr_frac >= 0.83:
                score += 0.15
                has_effort_indicator = True
            elif hr_frac < 0.78:
                score -= 0.18
                explicit_submax = True

    # 2. Subjective RPE signal
    if rpe is not None:
        if rpe >= 9.0:
            score += 0.45
            has_effort_indicator = True
        elif rpe >= 8.0:
            score += 0.30
            has_effort_indicator = True
        elif rpe >= 7.0:
            score += 0.10
            has_effort_indicator = True
        elif rpe <= 5.5:
            score -= 0.25
            explicit_submax = True

    # 3. Effort structure, W'bal depletion, Intensity & Pacing (never promotes flat Z2 cruises or choppy long slices!)
    if dur_sec >= 180:
        w_over_ride = (float(w_val) / ride_avg_w) if ride_avg_w > 60.0 else 1.0
        seg_paced_clean = bool(
            vi_seg is not None and float(vi_seg) <= 1.06
            and (split_drift_pct is None or split_drift_pct <= 8.0)
        )
        is_dedicated_effort = bool(
            (lead_in_ratio is not None and lead_in_ratio >= 1.20)
            or w_over_ride >= 1.18
            or (dur_sec < 600 and (if_val >= 0.85 or (w_bal_min is not None and float(w_bal_min) <= 40.0)))
            or (dur_sec >= 600 and seg_paced_clean and w_over_ride >= 1.12)
        )
        if not explicit_submax:
            # Ride-level W'bal & IF prove *some* hard bout occurred, but for >=10m durations require segment pacing
            # or sustained elevation so a single short climb doesn't falsely certify a casual 20m slice!
            long_scale = 1.0 if (dur_sec < 600 or seg_paced_clean) else 0.45
            if w_bal_min is not None:
                wb = float(w_bal_min)
                if wb <= 15.0:
                    score += 0.35 * long_scale
                    has_effort_indicator = True
                elif wb <= 25.0:
                    score += 0.22 * long_scale
                    has_effort_indicator = True
                elif wb <= 40.0:
                    score += 0.10 * long_scale
                    has_effort_indicator = True
            if if_val >= 0.90:
                score += 0.20 * long_scale
                has_effort_indicator = True
            elif if_val >= 0.85:
                score += 0.10 * long_scale
                has_effort_indicator = True
            kj_sup = float(act.get("kj_above_cp") or 0.0)
            if kj_sup >= 20.0 and w_bal_min is None:
                # Legacy/minimal activity without W'bal stream but verified high supra-CP work
                score += 0.40 if kj_sup >= 25.0 else 0.25
                has_effort_indicator = True
            if lead_in_ratio is not None and lead_in_ratio >= 1.25:
                score += 0.15
                has_effort_indicator = True
            elif w_over_ride >= 1.22:
                score += 0.10
                has_effort_indicator = True
            # Award steady-pacing credit ONLY on dedicated efforts (not flat Z2 cruises)
            if is_dedicated_effort and vi_seg is not None:
                if float(vi_seg) <= 1.05:
                    score += 0.18
                elif float(vi_seg) <= 1.10:
                    score += 0.08
                elif float(vi_seg) > 1.22:
                    score -= 0.08
                if split_drift_pct is not None and split_drift_pct <= 8.0:
                    score += 0.12
    else:
        # Short sprint efforts (5s..1m): HR lags; evaluate surge over ride average & proximity
        if ride_avg_w > 60.0 and (float(w_val) / ride_avg_w) >= 2.2:
            score += 0.45
            has_effort_indicator = True
        elif w_val >= 650:
            score += 0.35
            has_effort_indicator = True

    # 4. Positive-only 365d proximity bonus (NEVER a negative veto!)
    if best_365d_w > 0 and has_effort_indicator and not explicit_submax:
        rel_365 = float(w_val) / float(best_365d_w)
        if rel_365 >= 0.96:
            score += 0.30
        elif rel_365 >= 0.92:
            score += 0.15

    score = max(0.0, min(1.0, score))
    if field_test_bypass:
        score = max(score, 0.85)
    score = round(score, 2)

    if score >= 0.70:
        auth_class = "verified_max"
    elif score >= 0.50:
        auth_class = "likely_max"
    else:
        auth_class = "submax"

    return {
        "w": int(w_val),
        "date": d_iso,
        "act_id": str(act.get("id") or ""),
        "name": nm_raw[:60],
        "age_days": int(age_days),
        "indoor": is_indoor,
        "kj_before": int(kj_before) if kj_before is not None else None,
        "vi": round(float(vi_val), 2) if vi_val is not None else None,
        "avg_hr": int(round(float(eff_avg_hr))) if eff_avg_hr is not None else None,
        "max_hr": int(round(float(eff_max_hr))) if eff_max_hr is not None else None,
        "rpe": round(float(rpe), 1) if rpe is not None else None,
        "authenticity": score,
        "auth_class": auth_class,
        "field_test_bypass": field_test_bypass,
        "split_drift_pct": split_drift_pct,
        "lead_in_ratio": lead_in_ratio,
        "fresh_start": fresh_start,
        "w_bal_min_pct": float(w_bal_min) if w_bal_min is not None else None,
    }


def aggregate_epoch_curves(
    activities: list[dict[str, Any]],
    today: dt.date | None = None,
    profile: dict[str, Any] | None = None,
    cal_items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute multi-epoch (`42d`, `90d`, `180d`, `365d`, `all_time`) Fresh MMP, Peak Provenance, Fatigued MMP, Durability, Run Splits & yearly buckets."""
    ref_today = today or dt.date.today()
    epochs = (("42d", 42), ("90d", 90), ("180d", 180), ("365d", 365))
    all_epoch_names = ("42d", "90d", "180d", "365d", "all_time")
    fresh_ep: dict[str, dict[str, int]] = {lbl: {} for lbl, _ in COACH_DURATIONS}
    fresh_winners: dict[str, dict[str, tuple[int, dict[str, Any], int]]] = {ep: {} for ep in all_epoch_names}
    fatig_ep: dict[str, dict[str, int]] = {lbl: {} for lbl, _ in COACH_DURATIONS}
    dur_ep: dict[str, dict[str, dict[str, int]]] = {
        tier_k: {lbl: {} for lbl in ("5s", "15s", "1m", "5m", "10m", "20m", "60m")}
        for tier_k, _ in DURABILITY_TIERS
    }
    run_ep: dict[str, dict[str, tuple[float, str]]] = {d: {} for d, _ in RUN_SPLIT_DISTANCES}
    quarterly: dict[str, dict[str, Any]] = {}
    yearly: dict[str, dict[str, Any]] = {}

    field_test_dates: set[str] = set()
    for it in cal_items or []:
        if not isinstance(it, dict):
            continue
        if it.get("kind") == "workout" and str(it.get("subkind") or "").lower() == "cycling":
            if _FIELD_TEST_TITLE_RX.search(str(it.get("what") or "")):
                st_d = it.get("start")
                if isinstance(st_d, dt.date):
                    field_test_dates.add(st_d.isoformat())
                elif isinstance(st_d, str) and len(st_d) >= 10:
                    field_test_dates.add(st_d[:10])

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
                    cur_at = fresh_winners["all_time"].get(dur_lbl)
                    if cur_at is None or ival > cur_at[0] or (ival == cur_at[0] and age < cur_at[2]):
                        fresh_ep[dur_lbl]["all_time"] = ival
                        fresh_winners["all_time"][dur_lbl] = (ival, a, age)
                    for ep_name, ep_days in epochs:
                        if age <= ep_days:
                            cur_ep = fresh_winners[ep_name].get(dur_lbl)
                            if cur_ep is None or ival > cur_ep[0] or (ival == cur_ep[0] and age < cur_ep[2]):
                                fresh_ep[dur_lbl][ep_name] = ival
                                fresh_winners[ep_name][dur_lbl] = (ival, a, age)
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

    # Second pass: compute deadlock-free Peak Provenance & Authenticity per epoch
    hr_max_val = float((profile or {}).get("hr_max")) if (profile and profile.get("hr_max")) else None
    epoch_provenance: dict[str, dict[str, dict[str, Any]]] = {ep: {} for ep in all_epoch_names}
    for ep_name in all_epoch_names:
        for dur_lbl, (w_win, act_win, age_win) in fresh_winners[ep_name].items():
            best_365 = int(fresh_ep.get(dur_lbl, {}).get("365d") or fresh_ep.get(dur_lbl, {}).get("all_time") or 0)
            epoch_provenance[ep_name][dur_lbl] = _score_peak_provenance(
                act=act_win,
                dur_lbl=dur_lbl,
                w_val=w_win,
                age_days=age_win,
                best_365d_w=best_365,
                hr_max=hr_max_val,
                field_test_dates=field_test_dates,
            )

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
        "epochs": list(all_epoch_names),
        "fresh": fresh_ep,
        "epoch_provenance": epoch_provenance,
        "fatigued_1500kj": fatig_ep,
        "durability_tiers": dur_ep,
        "run_splits": run_ep,
        "quarterly": q_sorted,
        "yearly": y_sorted,
    }


# ---------------------------------------------------------------------------
# 7B. Hybrid Multi-Horizon Capability Engine (Stage 1 — 0 LLM Tokens, Non-Circular)
# ---------------------------------------------------------------------------

def _detect_illness_days(
    activities: list[dict[str, Any]],
    readiness_rows: list[dict[str, Any]] | None,
    cal_items: list[dict[str, Any]] | None,
    start_date: dt.date,
    end_date: dt.date,
) -> set[dt.date]:
    """Detect illness/injury days from wearables, `[sick]` notes, calendar `[blocked]`, and Strava-only >=10d gaps."""
    illness_days: set[dt.date] = set()
    keyword_dates: set[dt.date] = set()

    # 1. Readiness rows (`[sick]` / illness text or severe multi-marker biometric anomaly)
    for r in readiness_rows or []:
        if not isinstance(r, dict) or not r.get("date"):
            continue
        try:
            rd = dt.date.fromisoformat(str(r["date"])[:10])
        except ValueError:
            continue
        if rd < start_date - dt.timedelta(days=14) or rd > end_date:
            continue
        notes = str(r.get("notes") or "")
        if _ILLNESS_TEXT_RX.search(notes) or r.get("illness_alert") is True:
            illness_days.add(rd)
            keyword_dates.add(rd)
        elif (
            r.get("skin_temp_delta_c") is not None and float(r["skin_temp_delta_c"]) >= 0.50
            and r.get("resp_rate_brpm") is not None and float(r["resp_rate_brpm"]) >= 17.5
        ):
            illness_days.add(rd)

    # 2. Calendar `[blocked]` illness/injury ranges
    for it in cal_items or []:
        if not isinstance(it, dict) or it.get("kind") != "blocked":
            continue
        if not _ILLNESS_TEXT_RX.search(str(it.get("what") or "")):
            continue
        st_d = it.get("start")
        en_d = it.get("end") or st_d
        if isinstance(st_d, str):
            try:
                st_d = dt.date.fromisoformat(st_d[:10])
            except ValueError:
                continue
        if isinstance(en_d, str):
            try:
                en_d = dt.date.fromisoformat(en_d[:10])
            except ValueError:
                en_d = st_d
        if not isinstance(st_d, dt.date) or not isinstance(en_d, dt.date):
            continue
        cur = max(start_date, st_d)
        stop = min(end_date, en_d)
        while cur <= stop:
            illness_days.add(cur)
            keyword_dates.add(cur)
            cur += dt.timedelta(days=1)

    # 3. Activity titles/feedback illness keywords + Strava-only >=10d gap attribution
    act_dates: set[dt.date] = set()
    for a in activities or []:
        if not isinstance(a, dict) or not a.get("date"):
            continue
        try:
            ad = dt.date.fromisoformat(str(a["date"])[:10])
        except ValueError:
            continue
        act_dates.add(ad)
        blob = f"{a.get('name') or ''} {a.get('feedback') or ''}"
        if _ILLNESS_TEXT_RX.search(blob):
            keyword_dates.add(ad)

    # Any unbroken >= 10d zero-activity gap adjacent (within 3d) to an illness/injury keyword marks the gap as illness
    if keyword_dates:
        cur = start_date
        while cur <= end_date:
            if cur in act_dates:
                cur += dt.timedelta(days=1)
                continue
            gap_start = cur
            while cur <= end_date and cur not in act_dates:
                cur += dt.timedelta(days=1)
            gap_end = cur - dt.timedelta(days=1)
            if (gap_end - gap_start).days + 1 >= 10:
                if any(gap_start - dt.timedelta(days=3) <= kd <= gap_end + dt.timedelta(days=3) for kd in keyword_dates):
                    gd = gap_start
                    while gd <= gap_end:
                        illness_days.add(gd)
                        gd += dt.timedelta(days=1)

    return illness_days


def compute_detraining_ode(
    activities: list[dict[str, Any]],
    t_ref: dt.date,
    peak_cp_w: float,
    profile: dict[str, Any] | None = None,
    readiness_rows: list[dict[str, Any]] | None = None,
    cal_items: list[dict[str, Any]] | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Continuous 3-pool daily detraining/retraining ODE over `[t_ref .. today]` (Fast / Structural / Long-Layoff).

    Never depends on `working_cp_w` (strictly non-circular).
    """
    ref_today = today or dt.date.today()
    if ref_today <= t_ref:
        return {
            "t_ref": t_ref.isoformat(),
            "days_since_max": 0,
            "days_since_aerobic": 0,
            "r_detrain": 1.0,
            "loss_fast": 0.0,
            "loss_struct": 0.0,
            "loss_long": 0.0,
            "ctl_ref": None,
            "ctl_now_eff": None,
            "hi_14d_now": 0,
            "illness_days": 0,
            "low_vol_streak_days": 0,
        }

    hr_max = float((profile or {}).get("hr_max")) if (profile and profile.get("hr_max")) else None
    warm_start = t_ref - dt.timedelta(days=90)

    daily_cyc_tss: dict[dt.date, float] = {}
    daily_run_tss: dict[dt.date, float] = {}
    daily_aero_h: dict[dt.date, float] = {}
    hi_days: set[dt.date] = set()
    str_days: set[dt.date] = set()
    aero_days: set[dt.date] = set()

    for a in activities or []:
        if not isinstance(a, dict) or not a.get("date"):
            continue
        try:
            ad = dt.date.fromisoformat(str(a["date"])[:10])
        except ValueError:
            continue
        if ad < warm_start or ad > ref_today:
            continue
        sp = str(a.get("sport") or "cycling").strip().lower()
        dur_m = float(a.get("duration_min") or 0.0)
        tss_v, _m = compute_activity_load(a, profile=profile, cp_watts=peak_cp_w)
        if sp == "cycling":
            daily_cyc_tss[ad] = daily_cyc_tss.get(ad, 0.0) + tss_v
            if dur_m >= 15.0:
                aero_days.add(ad)
                daily_aero_h[ad] = daily_aero_h.get(ad, 0.0) + (dur_m / 60.0)
            np_v = float(a.get("np_w") or a.get("avg_w") or 0.0)
            if_v = (np_v / peak_cp_w) if (np_v > 0 and peak_cp_w > 0) else float(a.get("if") or 0.0)
            eff_max_hr = a.get("max_hr") or a.get("intraday_max_hr")
            rpe_v = _extract_activity_rpe(a)
            if (
                (dur_m >= 20.0 and if_v >= 0.82)
                or float(a.get("kj_above_cp") or 0.0) >= 5.0
                or (hr_max and eff_max_hr and float(eff_max_hr) >= 0.88 * hr_max)
                or (rpe_v is not None and rpe_v >= 7.5)
            ):
                hi_days.add(ad)
        elif sp == "running":
            daily_run_tss[ad] = daily_run_tss.get(ad, 0.0) + tss_v
            if dur_m >= 15.0:
                aero_days.add(ad)
                daily_aero_h[ad] = daily_aero_h.get(ad, 0.0) + (dur_m / 60.0)
            eff_max_hr = a.get("max_hr") or a.get("intraday_max_hr")
            rpe_v = _extract_activity_rpe(a)
            if (hr_max and eff_max_hr and float(eff_max_hr) >= 0.88 * hr_max) or (rpe_v is not None and rpe_v >= 7.5) or tss_v >= 65.0:
                hi_days.add(ad)
        elif sp == "strength":
            if dur_m >= 20.0 or tss_v >= 15.0:
                str_days.add(ad)

    illness_days = _detect_illness_days(activities, readiness_rows, cal_items, t_ref, ref_today)

    # Warm-start rolling 42d CTL_cyc & CTL_run from `warm_start` through `t_ref`
    ctl_cyc = 0.0
    ctl_run = 0.0
    cur = warm_start
    last_aero: dt.date | None = None
    while cur <= t_ref:
        ctl_cyc += (daily_cyc_tss.get(cur, 0.0) - ctl_cyc) / 42.0
        ctl_run += (daily_run_tss.get(cur, 0.0) - ctl_run) / 42.0
        if cur in aero_days:
            last_aero = cur
        cur += dt.timedelta(days=1)

    ctl_ref = max(25.0, ctl_cyc + 0.55 * ctl_run)
    loss_fast = 0.0
    loss_struct = 0.0
    loss_long = 0.0
    low_vol_streak = 0
    illness_cnt = 0
    hi_14d_now = 0
    days_since_aero = 0

    span_days = (ref_today - t_ref).days
    for step in range(1, span_days + 1):
        d = t_ref + dt.timedelta(days=step)
        ctl_cyc += (daily_cyc_tss.get(d, 0.0) - ctl_cyc) / 42.0
        ctl_run += (daily_run_tss.get(d, 0.0) - ctl_run) / 42.0
        if d in aero_days:
            last_aero = d
        days_since_aero = (d - last_aero).days if last_aero is not None else step

        w14_lo = d - dt.timedelta(days=13)
        w7_lo = d - dt.timedelta(days=6)
        hi_14d = sum(1 for hd in hi_days if w14_lo <= hd <= d)
        str_7d = sum(1 for sd in str_days if w7_lo <= sd <= d)
        vol_7d_h = sum(daily_aero_h.get(d - dt.timedelta(days=k), 0.0) for k in range(7))
        hi_14d_now = hi_14d

        if vol_7d_h < 1.5:
            low_vol_streak += 1
        else:
            low_vol_streak = 0

        if days_since_aero >= 7:
            s_d = 0.0
        else:
            ctl_eff = ctl_cyc + 0.55 * ctl_run
            vol_ratio = min(1.0, ctl_eff / ctl_ref)
            hi_ratio = min(1.0, hi_14d / 2.0)
            str_bonus = 0.08 if str_7d >= 1 else 0.0
            s_d = max(0.0, min(1.0, 0.45 * vol_ratio + 0.55 * hi_ratio + str_bonus))

        is_sick = d in illness_days
        if is_sick:
            illness_cnt += 1
        decay_mult = 1.4 if is_sick else 1.0

        # Pool 1: Fast (plasma volume / sharpness, max -6%, tau_decay=14d, tau_rebound=7d)
        target_fast = 0.06 * (1.0 - s_d)
        if target_fast > loss_fast:
            loss_fast += (target_fast - loss_fast) * (1.0 - math.exp(-decay_mult / 14.0))
        else:
            loss_fast += (target_fast - loss_fast) * (1.0 - math.exp(-1.0 / 7.0))

        # Pool 2: Structural (mitochondria / enzymes, max -14%, tau_decay=45d after day 14, tau_rebound=35d)
        target_struct = (0.14 * (1.0 - 0.85 * s_d)) if step > 14 else 0.0
        if target_struct > loss_struct:
            loss_struct += (target_struct - loss_struct) * (1.0 - math.exp(-decay_mult / 45.0))
        else:
            loss_struct += (target_struct - loss_struct) * (1.0 - math.exp(-1.0 / 35.0))

        # Pool 3: Long-Layoff (>90d deep inactivity <1.5 h/wk, max additional -15%, tau_decay=120d, tau_rebound=60d)
        target_long = 0.15 if low_vol_streak > 90 else 0.0
        if target_long > loss_long:
            loss_long += (target_long - loss_long) * (1.0 - math.exp(-decay_mult / 120.0))
        else:
            loss_long += (target_long - loss_long) * (1.0 - math.exp(-1.0 / 60.0))

    r_detrain = max(0.65, min(1.00, 1.0 - (loss_fast + loss_struct + loss_long)))
    return {
        "t_ref": t_ref.isoformat(),
        "days_since_max": span_days,
        "days_since_aerobic": days_since_aero,
        "r_detrain": round(r_detrain, 4),
        "loss_fast": round(loss_fast, 4),
        "loss_struct": round(loss_struct, 4),
        "loss_long": round(loss_long, 4),
        "ctl_ref": round(ctl_ref, 1),
        "ctl_now_eff": round(ctl_cyc + 0.55 * ctl_run, 1),
        "hi_14d_now": hi_14d_now,
        "illness_days": illness_cnt,
        "low_vol_streak_days": low_vol_streak,
    }


def compute_submax_ef_likelihood(
    activities: list[dict[str, Any]],
    t_ref: dt.date,
    peak_cp_w: float,
    profile: dict[str, Any] | None = None,
    readiness_rows: list[dict[str, Any]] | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Confounder-safe Submaximal EF (`NP/HR`), `HR(P)` linear regression & LSCT likelihood for Bayesian fusion.

    Enforces:
      - Strict intensity bin matching (`Z2: 60–75% CP_peak`, `Tempo: 76–88% CP_peak`), `VI <= 1.06`, `dur >= 30m`, `|dec| <= 6%`
      - Strict thermal gate: `temp_c in [8.0, 24.0] °C` & `temp_max_c <= 26.0 °C` (else tagged & excluded from auto-update!)
      - Altitude gate: `elev_avg_m <= 1200 m`
      - Strict Indoor vs Outdoor separation (indoor also requires `|ΔT| <= 3.0 °C`)
      - Autonomic exclusion (`illness_alert`, `RHR >= base + 5`, `ln_rmssd < base - 1.5 * SD`)
      - Plasma-volume transient damping (`0.35x` weight for first `<= 3` rides after `>= 14d` low-volume gap)
      - Source weighting: chest strap `1.0x`, wearable intraday 5m `0.6x`, LSCT `2.0x`
    """
    ref_today = today or dt.date.today()
    hr_max = float((profile or {}).get("hr_max")) if (profile and profile.get("hr_max")) else None
    rhr_prof = float((profile or {}).get("rhr")) if (profile and profile.get("rhr")) else None

    # Build autonomic readiness index per date (28d baseline RHR & ln RMSSD)
    rdy_by_d: dict[str, dict[str, Any]] = {}
    rhr_all: list[float] = []
    ln_hrv_all: list[float] = []
    for r in readiness_rows or []:
        if not isinstance(r, dict) or not r.get("date"):
            continue
        dk = str(r["date"])[:10]
        rdy_by_d[dk] = r
        if r.get("rhr") is not None and float(r["rhr"]) > 25.0:
            rhr_all.append(float(r["rhr"]))
        if r.get("hrv_rmssd") is not None and float(r["hrv_rmssd"]) > 5.0:
            ln_hrv_all.append(math.log(float(r["hrv_rmssd"])))
    base_rhr = statistics.median(rhr_all) if len(rhr_all) >= 3 else rhr_prof
    ln_hrv_mean = (sum(ln_hrv_all) / len(ln_hrv_all)) if len(ln_hrv_all) >= 4 else None
    ln_hrv_sd = statistics.pstdev(ln_hrv_all) if len(ln_hrv_all) >= 4 else None

    # Track daily aerobic hours for plasma-volume transient detection (>= 14d low-vol < 1.5 h/wk)
    daily_aero_h: dict[dt.date, float] = {}
    cyc_dates_sorted: list[dt.date] = []
    for a in activities or []:
        if not isinstance(a, dict) or not a.get("date"):
            continue
        try:
            ad = dt.date.fromisoformat(str(a["date"])[:10])
        except ValueError:
            continue
        sp = str(a.get("sport") or "cycling").lower()
        if sp in ("cycling", "running"):
            daily_aero_h[ad] = daily_aero_h.get(ad, 0.0) + float(a.get("duration_min") or 0.0) / 60.0
        if is_valid_cycling_power_activity(a):
            cyc_dates_sorted.append(ad)
    cyc_dates_sorted = sorted(set(cyc_dates_sorted))

    def _is_plasma_transient(ad: dt.date) -> bool:
        # Check if prior 14d had < 3.0 h total (<1.5 h/wk avg) and <= 3 rides since that gap
        recent_rides = [d for d in cyc_dates_sorted if (ad - dt.timedelta(days=10)) <= d <= ad]
        if len(recent_rides) > 3:
            return False
        first_reentry = recent_rides[0] if recent_rides else ad
        prior_14_h = sum(daily_aero_h.get(first_reentry - dt.timedelta(days=k), 0.0) for k in range(1, 15))
        return prior_14_h < 3.0

    recent_lo = ref_today - dt.timedelta(days=28)
    base_lo = t_ref - dt.timedelta(days=60)
    base_hi = t_ref + dt.timedelta(days=14)
    year_lo = ref_today - dt.timedelta(days=365)

    clean_recent: list[dict[str, Any]] = []
    clean_base: list[dict[str, Any]] = []
    clean_base_365: list[dict[str, Any]] = []
    lsct_recent: list[dict[str, Any]] = []
    lsct_base: list[dict[str, Any]] = []
    confounder_tags: list[str] = []
    excluded_recent = 0

    def _add_tag(tag: str) -> None:
        if tag not in confounder_tags:
            confounder_tags.append(tag)

    for a in activities or []:
        if not is_valid_cycling_power_activity(a) or not a.get("date"):
            continue
        try:
            ad = dt.date.fromisoformat(str(a["date"])[:10])
        except ValueError:
            continue
        if ad > ref_today or ad < year_lo:
            continue
        d_iso = ad.isoformat()
        env = "indoor" if _activity_is_indoor(a) else "outdoor"
        is_recent = ad >= recent_lo and (ad > t_ref or (ref_today - t_ref).days <= 14)

        # Autonomic exclusion check on ride date
        r_row = rdy_by_d.get(d_iso)
        autonomic_bad = False
        if r_row:
            if r_row.get("illness_alert") is True or _ILLNESS_TEXT_RX.search(str(r_row.get("notes") or "")):
                autonomic_bad = True
            elif base_rhr and r_row.get("rhr") is not None and float(r_row["rhr"]) >= base_rhr + 5.0:
                autonomic_bad = True
            elif ln_hrv_mean is not None and ln_hrv_sd is not None and r_row.get("hrv_rmssd") and float(r_row["hrv_rmssd"]) > 5.0:
                if math.log(float(r_row["hrv_rmssd"])) < (ln_hrv_mean - 1.5 * ln_hrv_sd):
                    autonomic_bad = True

        # Check LSCT (standardized warmup: 2.0x weight)
        lc = a.get("lsct")
        if isinstance(lc, dict) and lc.get("stage2_80pct_w") and not autonomic_bad:
            lc_pt = {
                "date": d_iso,
                "env": env,
                "s2_w": float(lc["stage2_80pct_w"]),
                "s3_w": float(lc["stage3_90pct_w"]) if lc.get("stage3_90pct_w") else None,
                "temp_c": a.get("temp_c"),
                "weight": 2.0,
            }
            if is_recent:
                lsct_recent.append(lc_pt)
            if base_lo <= ad <= base_hi:
                lsct_base.append(lc_pt)

        # Resolve HR & source weight
        if a.get("avg_hr") and float(a["avg_hr"]) > 60.0:
            avg_hr = float(a["avg_hr"])
            src_w = 1.0
        elif a.get("intraday_avg_hr") and float(a["intraday_avg_hr"]) > 60.0:
            avg_hr = float(a["intraday_avg_hr"])
            src_w = 0.6
        else:
            continue

        np_w = float(a.get("np_w") or a.get("avg_w") or 0.0)
        avg_w = float(a.get("avg_w") or np_w)
        dur_m = float(a.get("duration_min") or 0.0)
        if np_w <= 60.0 or avg_w <= 60.0 or dur_m < 30.0:
            continue
        vi = np_w / avg_w
        dec = a.get("steady_decoupling_pct") if a.get("steady_decoupling_pct") is not None else a.get("decoupling_pct")
        if vi > 1.06 or (dec is not None and abs(float(dec)) > 6.0):
            continue

        rel_p = np_w / max(1.0, peak_cp_w)
        if 0.60 <= rel_p <= 0.75:
            p_bin = "z2"
        elif 0.76 <= rel_p <= 0.88:
            p_bin = "tempo"
        else:
            continue

        # Environmental & Autonomic confounder gates
        t_c = a.get("temp_c")
        t_max = a.get("temp_max_c")
        elev = a.get("elev_avg_m")
        excl_reason = None
        if autonomic_bad:
            excl_reason = "autonomic_stress_excluded"
        elif elev is not None and float(elev) > 1200.0:
            excl_reason = "altitude_bias"
        elif t_c is None:
            excl_reason = "temp_unknown"
        elif float(t_c) < 8.0:
            excl_reason = "cold_vasoconstriction_bias"
        elif float(t_c) > 24.0 or (t_max is not None and float(t_max) > 26.0):
            excl_reason = "heat_drift_bias"

        if excl_reason:
            if is_recent:
                _add_tag(excl_reason)
                excluded_recent += 1
            continue

        w_eff = src_w
        is_pv = False
        if is_recent and _is_plasma_transient(ad):
            w_eff *= 0.35
            is_pv = True
            _add_tag("plasma_volume_transient")

        pt = {
            "date": d_iso,
            "env": env,
            "bin": p_bin,
            "np_w": np_w,
            "avg_hr": avg_hr,
            "ef": np_w / avg_hr,
            "temp_c": float(t_c),
            "weight": round(w_eff, 3),
            "plasma_transient": is_pv,
        }
        if is_recent:
            clean_recent.append(pt)
        if base_lo <= ad <= base_hi:
            clean_base.append(pt)
        if ad < recent_lo:
            clean_base_365.append(pt)

    # Compare LSCT first (2.0x weight), then linear HR(P) regression (>=3 pts spanning >=35W), else bin-matched EF
    ratios_weighted: list[tuple[float, float]] = []
    methods_used: list[str] = []

    # 1. LSCT matched comparison (same env)
    for lr in lsct_recent:
        lb_same = [x for x in lsct_base if x["env"] == lr["env"]]
        if lb_same:
            b_med = statistics.median(x["s2_w"] for x in lb_same)
            if b_med > 50.0:
                ratios_weighted.append((lr["s2_w"] / b_med, lr["weight"]))
                if "lsct" not in methods_used:
                    methods_used.append("lsct")

    # 2. Same-environment HR(P) regression or bin-matched EF ratio
    base_pool = clean_base if clean_base else clean_base_365
    for env in ("outdoor", "indoor"):
        r_env = [p for p in clean_recent if p["env"] == env]
        b_env = [p for p in base_pool if p["env"] == env]
        if not r_env or not b_env:
            if r_env and not b_env:
                _add_tag(f"no_{env}_baseline")
            continue

        # Indoor thermal matching: require |ΔT| <= 3.0 °C against baseline median temp
        if env == "indoor":
            b_temp_med = statistics.median(p["temp_c"] for p in b_env)
            r_matched_t = [p for p in r_env if abs(p["temp_c"] - b_temp_med) <= 3.0]
            if len(r_matched_t) < len(r_env):
                _add_tag("indoor_temp_mismatch")
            r_env = r_matched_t
            if not r_env:
                continue

        # Try linear HR(P) = HR_0 + k*P if >= 3 recent points span >= 35W AND baseline also spans >= 35W
        r_span = (max(p["np_w"] for p in r_env) - min(p["np_w"] for p in r_env)) if len(r_env) >= 3 else 0.0
        b_span = (max(p["np_w"] for p in b_env) - min(p["np_w"] for p in b_env)) if len(b_env) >= 3 else 0.0
        reg_ok = False
        if len(r_env) >= 3 and len(b_env) >= 3 and r_span >= 35.0 and b_span >= 35.0:
            kr, h0r, r2r = _ols_linear([p["np_w"] for p in r_env], [p["avg_hr"] for p in r_env])
            kb, h0b, r2b = _ols_linear([p["np_w"] for p in b_env], [p["avg_hr"] for p in b_env])
            if kr > 0.05 and kb > 0.05 and r2r >= 0.60 and r2b >= 0.60:
                if hr_max and rhr_prof and hr_max > rhr_prof + 30:
                    hr_tgt = rhr_prof + 0.75 * (hr_max - rhr_prof)
                elif hr_max:
                    hr_tgt = 0.80 * hr_max
                else:
                    hr_tgt = statistics.median(p["avg_hr"] for p in b_env)
                p_r_tgt = (hr_tgt - h0r) / kr
                p_b_tgt = (hr_tgt - h0b) / kb
                if p_r_tgt > 80.0 and p_b_tgt > 80.0:
                    w_sum_env = sum(p["weight"] for p in r_env)
                    ratios_weighted.append((p_r_tgt / p_b_tgt, w_sum_env))
                    methods_used.append(f"hr_power_reg_{env}")
                    reg_ok = True

        if not reg_ok:
            for p_bin in ("z2", "tempo"):
                rb = [p for p in r_env if p["bin"] == p_bin]
                bb = [p for p in b_env if p["bin"] == p_bin]
                if not rb or not bb:
                    continue
                b_ef_med = statistics.median(p["ef"] for p in bb)
                if b_ef_med > 0.3:
                    for rp in rb:
                        ratios_weighted.append((rp["ef"] / b_ef_med, rp["weight"]))
                    m_lbl = f"bin_{env}_{p_bin}"
                    if m_lbl not in methods_used:
                        methods_used.append(m_lbl)

    if not ratios_weighted:
        return {
            "ef_ratio": None,
            "mu_ef_w": None,
            "sigma_ef_w": None,
            "n_eff": 0.0,
            "matched_pairs": 0,
            "method": None,
            "confounder_tags": confounder_tags,
            "excluded_recent": excluded_recent,
        }

    w_tot = sum(w for _r, w in ratios_weighted)
    raw_ratio = sum(r * w for r, w in ratios_weighted) / max(1e-6, w_tot)
    ef_ratio = max(0.75, min(1.12, raw_ratio))
    mu_ef = peak_cp_w * ef_ratio
    sigma_ef = max(8.0, peak_cp_w * 0.055 / math.sqrt(max(0.35, w_tot)))

    return {
        "ef_ratio": round(ef_ratio, 4),
        "mu_ef_w": round(mu_ef, 1),
        "sigma_ef_w": round(sigma_ef, 1),
        "n_eff": round(w_tot, 2),
        "matched_pairs": len(ratios_weighted),
        "method": "+".join(methods_used),
        "confounder_tags": confounder_tags,
        "excluded_recent": excluded_recent,
    }


def resolve_active_working_cp(
    profile: dict[str, Any],
    deterministic_prior: dict[str, Any],
    cp_model_90d: dict[str, Any],
    peak_potential: dict[str, Any],
    recent_field_test: dict[str, Any] | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """4-Stage deterministic precedence cascade for Active Working CP/W' (TTL, Bridge Anchor & Downward Field Test)."""
    ref_today = today or dt.date.today()
    w_cp = profile.get("working_cp_w")
    w_wp = profile.get("working_w_prime_kj")
    w_src = profile.get("working_cp_source") or "profile"
    w_date = profile.get("working_cp_date")
    w_exp = profile.get("working_cp_expires")
    w_note = profile.get("working_cp_note")
    auto_accept = bool(profile.get("auto_accept_field_tests"))

    mu_post = deterministic_prior.get("prior_cp_w")
    floor_w = deterministic_prior.get("floor_w")
    ceiling_w = deterministic_prior.get("ceiling_w")
    pk_wp = peak_potential.get("peak_w_prime_kj")

    # Priority 1: Explicit verified field test within <= 14d (valid=True, SEE_CP <= 5%, SEE_W' <= 10%)
    if isinstance(recent_field_test, dict) and recent_field_test.get("valid") and recent_field_test.get("cp_w"):
        ft_cp = int(round(float(recent_field_test["cp_w"])))
        ft_wp = recent_field_test.get("w_prime_kj")
        ft_date = recent_field_test.get("date") or ref_today.isoformat()
        if w_cp is None or ft_cp >= int(w_cp):
            is_up = w_cp is not None and ft_cp > int(w_cp)
            return {
                "active_cp_w": ft_cp,
                "active_w_prime_kj": ft_wp if ft_wp is not None else (w_wp or pk_wp),
                "active_source": "field_test_upgrade" if is_up else "field_test_verified",
                "working_cp_status": "upgraded_by_field_test" if is_up else "verified_field_test",
                "status_banner": (
                    f"[FIELD_TEST BREAKTHROUGH {ft_date}] Verified CP {ft_cp}W > working {w_cp}W -> auto-upgraded!"
                    if is_up else ""
                ),
            }
        # Honest downward field test (`CP_test < working_cp_w`): immediately protect zones & prescriptions!
        return {
            "active_cp_w": ft_cp,
            "active_w_prime_kj": ft_wp if ft_wp is not None else (w_wp or pk_wp),
            "active_source": "field_test_auto_accepted" if auto_accept else "field_test_supersedes_working",
            "working_cp_status": "superseded_by_field_test",
            "status_banner": (
                f"[FIELD_TEST SUPERSEDES WORKING_CP {ft_date}] Verified field test {ft_cp}W < working {w_cp}W "
                f"-> using {ft_cp}W for zones/push"
                + (" (auto_accept_field_tests=true)" if auto_accept else "; confirm update via `coach set-profile --working-cp`!")
            ),
        }

    # Priority 2 & 3: Explicit `working_cp_w` set in profile.md (unexpired vs expired TTL)
    if w_cp is not None and int(w_cp) > 50:
        w_cp_i = int(w_cp)
        eff_wp = w_wp if w_wp is not None else (
            cp_model_90d.get("w_prime_kj") if cp_model_90d.get("valid") else (pk_wp or profile.get("w_prime_kj"))
        )
        expired = False
        if w_exp:
            try:
                expired = ref_today > dt.date.fromisoformat(str(w_exp)[:10])
            except ValueError:
                expired = False

        drift_pct = (abs(w_cp_i - float(mu_post)) / float(w_cp_i) * 100.0) if mu_post else 0.0

        if not expired:
            banner = ""
            if mu_post and drift_pct > 5.0:
                banner = (
                    f"[WORKING_CP DRIFT ADVISORY] Working {w_cp_i}W vs Prior {int(round(float(mu_post)))}W "
                    f"({drift_pct:.1f}% delta) — keeping {w_cp_i}W until {w_exp or 'manual update'}; consider LSCT check."
                )
            return {
                "active_cp_w": w_cp_i,
                "active_w_prime_kj": eff_wp,
                "active_source": f"working_anchor:{w_src}",
                "working_cp_status": "active",
                "status_banner": banner,
            }

        # Priority 3: Expired `working_cp_w`
        if not mu_post or drift_pct <= 5.0:
            return {
                "active_cp_w": w_cp_i,
                "active_w_prime_kj": eff_wp,
                "active_source": "working_cp_expired_stable",
                "working_cp_status": "expired_stable",
                "status_banner": (
                    f"[WORKING_CP EXPIRED {w_exp}] Drift {drift_pct:.1f}% <= 5% -> keeping {w_cp_i}W; renew TTL or run LSCT."
                ),
            }
        # Drift > 5% on expired working anchor -> conservative Bridge Anchor clamped to [floor_w, ceiling_w]
        raw_bridge = round(0.5 * w_cp_i + 0.5 * float(mu_post))
        lo_b = int(floor_w) if floor_w is not None else raw_bridge
        hi_b = int(ceiling_w) if ceiling_w is not None else raw_bridge
        bridge_w = int(max(lo_b, min(hi_b, raw_bridge)))
        return {
            "active_cp_w": bridge_w,
            "active_w_prime_kj": eff_wp,
            "active_source": "working_cp_expired_bridge",
            "working_cp_status": "expired_bridge",
            "status_banner": (
                f"[WORKING_CP EXPIRED BRIDGE {w_exp}] Working {w_cp_i}W vs Prior {int(round(float(mu_post)))}W "
                f"({drift_pct:.1f}% drift > 5%) -> bridge anchor {bridge_w}W (confirm via `coach set-profile --working-cp`)."
            ),
        }

    # Priority 4: No `working_cp_w` set -> authentic 90d fit -> deterministic prior -> profile CP/FTP
    if cp_model_90d.get("valid") and cp_model_90d.get("cp_w"):
        return {
            "active_cp_w": int(cp_model_90d["cp_w"]),
            "active_w_prime_kj": cp_model_90d.get("w_prime_kj"),
            "active_source": "cp_90d_verified",
            "working_cp_status": "unset",
            "status_banner": "",
        }
    if mu_post is not None and int(round(float(mu_post))) > 50:
        return {
            "active_cp_w": int(round(float(mu_post))),
            "active_w_prime_kj": pk_wp or profile.get("w_prime_kj"),
            "active_source": "deterministic_prior",
            "working_cp_status": "unset",
            "status_banner": (
                f"[NO MAX EFFORTS IN 90D] Using deterministic prior {int(round(float(mu_post)))}W "
                f"(band {floor_w}–{ceiling_w}W) instead of stale/submax 90d data — confirm or set `--working-cp`."
            ),
        }
    prof_cp = profile.get("cp_w") or profile.get("ftp_w")
    return {
        "active_cp_w": int(prof_cp) if prof_cp else None,
        "active_w_prime_kj": profile.get("w_prime_kj"),
        "active_source": "profile_anchor" if prof_cp else "uncalibrated",
        "working_cp_status": "unset",
        "status_banner": "",
    }


def compute_capability_state(
    activities: list[dict[str, Any]],
    curves: dict[str, Any],
    profile: dict[str, Any],
    readiness_rows: list[dict[str, Any]] | None = None,
    cal_items: list[dict[str, Any]] | None = None,
    cp_model_90d: dict[str, Any] | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Compute the complete non-circular Hybrid Multi-Horizon Capability State (Peak Potential + Prior + Active Working)."""
    ref_today = today or dt.date.today()
    hr_max = float(profile.get("hr_max")) if profile.get("hr_max") else None
    fresh = (curves or {}).get("fresh") or {}
    ep_prov = (curves or {}).get("epoch_provenance") or {}

    # 1. Solve authentic CP/W' across every horizon (90d, 180d, 365d, all_time)
    horizon_fits: dict[str, dict[str, Any]] = {}
    for ep in ("90d", "180d", "365d", "all_time"):
        mmp_ep = {lbl: fresh[lbl][ep] for lbl, _ in COACH_DURATIONS if fresh.get(lbl, {}).get(ep)}
        prov_ep = ep_prov.get(ep) or {}
        if ep == "90d" and cp_model_90d is not None:
            fit = cp_model_90d
        else:
            fit = solve_cp_w_prime(mmp_ep, provenance=prov_ep if prov_ep else None, hr_max=hr_max)
        # Attach latest anchor date among used anchors
        used_dates = [
            prov_ep[a_lbl]["date"]
            for a_lbl in (fit.get("anchors") or [])
            if isinstance(prov_ep.get(a_lbl), dict) and prov_ep[a_lbl].get("date")
        ]
        endurance_dates = [
            prov_ep[a_lbl]["date"]
            for a_lbl in (fit.get("anchors") or [])
            if a_lbl in ("5m", "8m", "10m", "12m", "20m")
            and isinstance(prov_ep.get(a_lbl), dict)
            and prov_ep[a_lbl].get("date")
        ]
        fit_copy = dict(fit)
        fit_copy["anchor_date"] = max(endurance_dates) if endurance_dates else (max(used_dates) if used_dates else None)
        horizon_fits[ep] = fit_copy

    # 2. Detect explicit verified field test within last <= 14 days (supports 3-day split tests!)
    recent_field_test: dict[str, Any] | None = None
    ft_cutoff = (ref_today - dt.timedelta(days=14)).isoformat()
    ft_dates_cal: set[str] = set()
    for it in cal_items or []:
        if isinstance(it, dict) and it.get("kind") == "workout" and str(it.get("subkind") or "").lower() == "cycling":
            if _FIELD_TEST_TITLE_RX.search(str(it.get("what") or "")):
                sd = it.get("start")
                if isinstance(sd, dt.date):
                    ft_dates_cal.add(sd.isoformat())
                elif isinstance(sd, str) and len(sd) >= 10:
                    ft_dates_cal.add(sd[:10])
    ft_acts = []
    for a in activities or []:
        if not is_valid_cycling_power_activity(a) or a.get("locked_for_records") or not a.get("date"):
            continue
        ad_s = str(a["date"])[:10]
        if ad_s < ft_cutoff or ad_s > ref_today.isoformat():
            continue
        wt_s = str(a.get("workout_type") or "").strip().lower()
        is_ft = bool(
            a.get("maximal_effort") is True
            or wt_s in ("1", "11", "race")
            or _FIELD_TEST_TITLE_RX.search(str(a.get("name") or ""))
            or ad_s in ft_dates_cal
        )
        if is_ft:
            ft_acts.append(a)
    if ft_acts:
        ft_curves = aggregate_epoch_curves(ft_acts, today=ref_today, profile=profile, cal_items=cal_items)
        ft_mmp = {lbl: ft_curves["fresh"][lbl]["42d"] for lbl, _ in COACH_DURATIONS if ft_curves["fresh"].get(lbl, {}).get("42d")}
        ft_prov = (ft_curves.get("epoch_provenance") or {}).get("42d") or {}
        ft_fit = solve_cp_w_prime(ft_mmp, provenance=ft_prov, hr_max=hr_max)
        if (
            ft_fit.get("valid")
            and (ft_fit.get("see_cp_pct") is None or float(ft_fit["see_cp_pct"]) <= 5.0)
            and (ft_fit.get("see_wp_pct") is None or float(ft_fit["see_wp_pct"]) <= 10.0)
        ):
            ft_dt = max(str(a["date"])[:10] for a in ft_acts)
            recent_field_test = {
                "valid": True,
                "cp_w": ft_fit["cp_w"],
                "w_prime_kj": ft_fit["w_prime_kj"],
                "date": ft_dt,
                "r2": ft_fit["r2"],
                "see_cp_pct": ft_fit["see_cp_pct"],
                "see_wp_pct": ft_fit["see_wp_pct"],
            }

    # 3. Select Peak Potential (Season/Career ceiling) AND ODE Reference Anchor `(ref_cp_w, ref_wp_kj, t_ref)`
    valid_season = [(ep, horizon_fits[ep]) for ep in ("90d", "180d", "365d") if horizon_fits[ep].get("valid") and horizon_fits[ep].get("cp_w")]
    valid_all = valid_season + ([("all_time", horizon_fits["all_time"])] if (horizon_fits["all_time"].get("valid") and horizon_fits["all_time"].get("cp_w")) else [])

    if valid_season:
        peak_ep, peak_fit = max(valid_season, key=lambda kv: int(kv[1]["cp_w"]))
    elif valid_all:
        peak_ep, peak_fit = valid_all[0]
    else:
        peak_ep, peak_fit = None, None

    peak_cp_w: int | None = int(peak_fit["cp_w"]) if peak_fit else None
    peak_wp_kj: float | None = peak_fit.get("w_prime_kj") if peak_fit else None
    peak_date_str: str | None = peak_fit.get("anchor_date") if peak_fit else None

    # Career all-time ceiling if higher than season ceiling
    at_fit = horizon_fits["all_time"]
    career_cp_w = int(at_fit["cp_w"]) if (at_fit.get("valid") and at_fit.get("cp_w")) else peak_cp_w

    # Reference anchor for ODE: most recent valid verified anchor (recent_field_test -> 90d -> 180d -> 365d -> all_time)
    ref_cp_w: float | None = None
    ref_wp_kj: float | None = None
    t_ref: dt.date | None = None
    ref_win: str | None = None
    if recent_field_test and recent_field_test.get("valid"):
        ref_cp_w = float(recent_field_test["cp_w"])
        ref_wp_kj = recent_field_test.get("w_prime_kj") or peak_wp_kj
        t_ref = dt.date.fromisoformat(recent_field_test["date"])
        ref_win = "field_test_14d"
        if peak_cp_w is None or int(round(ref_cp_w)) > peak_cp_w:
            peak_cp_w = int(round(ref_cp_w))
            peak_wp_kj = ref_wp_kj
            peak_date_str = recent_field_test["date"]
            peak_ep = "field_test_14d"
    else:
        for ep in ("90d", "180d", "365d", "all_time"):
            hf = horizon_fits[ep]
            if hf.get("valid") and hf.get("cp_w"):
                ref_cp_w = float(hf["cp_w"])
                ref_wp_kj = hf.get("w_prime_kj")
                ref_win = ep
                if hf.get("anchor_date"):
                    try:
                        t_ref = dt.date.fromisoformat(hf["anchor_date"])
                    except ValueError:
                        t_ref = None
                break

    # Fallback if no multi-anchor valid fit exists anywhere: check single verified >=12m/20m effort or profile cp_w/ftp_w (NEVER working_cp_w!)
    if ref_cp_w is None:
        prov_365 = ep_prov.get("365d") or ep_prov.get("all_time") or {}
        best_single_cp = None
        best_single_dt = None
        for d_k, t_s in (("20m", 1200.0), ("12m", 720.0)):
            pe_s = prov_365.get(d_k)
            if isinstance(pe_s, dict) and pe_s.get("w") and float(pe_s.get("authenticity") or 0.0) >= 0.70:
                est_cp = float(pe_s["w"]) - 20000.0 / t_s
                if best_single_cp is None or est_cp > best_single_cp:
                    best_single_cp = est_cp
                    best_single_dt = pe_s.get("date")
        if best_single_cp and best_single_cp > 80.0:
            ref_cp_w = best_single_cp
            peak_cp_w = int(round(best_single_cp))
            peak_ep = "single_anchor"
            peak_date_str = best_single_dt
            if best_single_dt:
                try:
                    t_ref = dt.date.fromisoformat(best_single_dt)
                except ValueError:
                    t_ref = None
        else:
            p_anc = profile.get("cp_w") or (profile.get("ftp_w") if profile.get("has_explicit_ftp") else None)
            if p_anc:
                ref_cp_w = float(p_anc)
                peak_cp_w = int(p_anc)
                peak_wp_kj = profile.get("w_prime_kj")
                peak_ep = "profile_only"

    peak_potential = {
        "peak_cp_w": peak_cp_w,
        "peak_w_prime_kj": peak_wp_kj,
        "peak_date": peak_date_str,
        "peak_window": peak_ep,
        "career_cp_w": career_cp_w,
    }

    # 4. Deterministic Prior (3-Pool ODE + Submax-EF Bayesian Fusion + 7-Pillar Physical W'-Floor)
    if ref_cp_w is None or ref_cp_w <= 50.0:
        detraining: dict[str, Any] = {}
        submax_ef: dict[str, Any] = {"ef_ratio": None, "n_eff": 0.0, "confounder_tags": []}
        det_prior = {
            "floor_w": None,
            "prior_cp_w": None,
            "ceiling_w": None,
            "sigma_w": None,
            "cp_phys_floor_42d": None,
            "confidence": "low",
            "evidence_state": "uncalibrated",
        }
    else:
        eff_t_ref = t_ref or ref_today
        detraining = compute_detraining_ode(
            activities=activities,
            t_ref=eff_t_ref,
            peak_cp_w=ref_cp_w,
            profile=profile,
            readiness_rows=readiness_rows,
            cal_items=cal_items,
            today=ref_today,
        )
        submax_ef = compute_submax_ef_likelihood(
            activities=activities,
            t_ref=eff_t_ref,
            peak_cp_w=ref_cp_w,
            profile=profile,
            readiness_rows=readiness_rows,
            today=ref_today,
        )

        age_ref = int(detraining.get("days_since_max") or 0)
        mu_prior = ref_cp_w * float(detraining.get("r_detrain") or 1.0)
        sigma_prior = max(6.0, ref_cp_w * min(0.085, 0.02 + 0.0005 * max(0, age_ref)))

        # Normal-Normal Bayesian update when clean matched submax EF / LSCT likelihood exists
        if submax_ef.get("mu_ef_w") is not None and submax_ef.get("sigma_ef_w") is not None and float(submax_ef.get("n_eff") or 0.0) > 0.0:
            tau_p = 1.0 / (sigma_prior ** 2)
            tau_e = 1.0 / (float(submax_ef["sigma_ef_w"]) ** 2)
            mu_post = (tau_p * mu_prior + tau_e * float(submax_ef["mu_ef_w"])) / (tau_p + tau_e)
            sigma_post = math.sqrt(1.0 / (tau_p + tau_e))
        else:
            mu_post = mu_prior
            sigma_post = sigma_prior

        # 7-Pillar Physical W'-Floor over 42d observed 20m / 30m / 60m (NEVER 0.95 * P_20m!)
        wp_ref_j = float((ref_wp_kj or peak_wp_kj or profile.get("w_prime_kj") or 20.0)) * 1000.0
        phys_cands: list[float] = []
        for dur_k, t_s in (("20m", 1200.0), ("30m", 1800.0), ("60m", 3600.0)):
            p_obs = (fresh.get(dur_k) or {}).get("42d")
            if p_obs and float(p_obs) > 0.0:
                phys_cands.append(float(p_obs) - (1.10 * wp_ref_j) / t_s)
        cp_phys_floor_42d = round(max(phys_cands), 1) if phys_cands else 0.0

        # Breakthrough-safe 90% CI envelope (Verifier-corrected)
        cap_peak = float(peak_cp_w or ref_cp_w)
        ceiling_f = max(min(cap_peak * 1.03, mu_post + 1.64 * sigma_post), cp_phys_floor_42d)
        floor_f = min(ceiling_f, max(cp_phys_floor_42d, mu_post - 1.64 * sigma_post))
        prior_f = max(floor_f, min(ceiling_f, mu_post))

        n_eff = float(submax_ef.get("n_eff") or 0.0)
        if recent_field_test and recent_field_test.get("valid"):
            conf, ev_state = "high", "verified_field_test"
        elif horizon_fits["90d"].get("valid") and age_ref <= 42:
            conf, ev_state = "high", "verified_recent"
        elif n_eff >= 1.5:
            conf, ev_state = ("medium-high" if age_ref <= 90 else "medium"), "submax_calibrated"
        elif age_ref <= 60:
            conf, ev_state = "medium", "detraining_prior_only"
        elif age_ref <= 120:
            conf, ev_state = "low", "stale_max_efforts"
        else:
            conf, ev_state = "low", "long_horizon_prior"

        det_prior = {
            "floor_w": int(round(floor_f)),
            "prior_cp_w": int(round(prior_f)),
            "ceiling_w": int(round(ceiling_f)),
            "mu_prior_ode_w": round(mu_prior, 1),
            "mu_post_w": round(mu_post, 1),
            "sigma_w": round(sigma_post, 1),
            "cp_phys_floor_42d": cp_phys_floor_42d if cp_phys_floor_42d > 0 else None,
            "confidence": conf,
            "evidence_state": ev_state,
            "ref_window": ref_win,
        }

    # 5. Resolve Active Working CP/W' via 4-Stage Precedence Cascade
    resolved = resolve_active_working_cp(
        profile=profile,
        deterministic_prior=det_prior,
        cp_model_90d=horizon_fits["90d"],
        peak_potential=peak_potential,
        recent_field_test=recent_field_test,
        today=ref_today,
    )

    working_anchor = {
        "working_cp_w": profile.get("working_cp_w"),
        "working_w_prime_kj": profile.get("working_w_prime_kj"),
        "source": profile.get("working_cp_source"),
        "set_date": profile.get("working_cp_date"),
        "expires_date": profile.get("working_cp_expires"),
        "note": profile.get("working_cp_note"),
        "status": resolved["working_cp_status"],
    }

    return {
        "peak_potential": peak_potential,
        "deterministic_prior": det_prior,
        "working_anchor": working_anchor,
        "active_cp_w": resolved["active_cp_w"],
        "active_w_prime_kj": resolved["active_w_prime_kj"],
        "active_source": resolved["active_source"],
        "status_banner": resolved["status_banner"],
        "detraining": detraining,
        "submax_ef": submax_ef,
        "recent_field_test": recent_field_test,
        "horizon_fits": {
            ep: {
                "valid": hf.get("valid"),
                "cp_w": hf.get("cp_w"),
                "w_prime_kj": hf.get("w_prime_kj"),
                "r2": hf.get("r2"),
                "see_cp_pct": hf.get("see_cp_pct"),
                "see_wp_pct": hf.get("see_wp_pct"),
                "anchor_date": hf.get("anchor_date"),
                "quality_flag": hf.get("quality_flag"),
            }
            for ep, hf in horizon_fits.items()
        },
    }


def format_peak_badge(prov_entry: dict[str, Any] | None) -> str:
    """Format a compact peak provenance badge (`✓ max (YYYY-MM-DD)` / `~ likely` / `~ submax`)."""
    if not isinstance(prov_entry, dict) or not prov_entry.get("w"):
        return "—"
    ac = str(prov_entry.get("auth_class") or "submax")
    d_str = str(prov_entry.get("date") or "").strip()
    if ac == "verified_max":
        tag = "✓ max"
    elif ac == "likely_max":
        tag = "~ likely"
    else:
        tag = "~ submax"
    return f"{tag} ({d_str})" if d_str else tag


def format_capability_envelope_md(cap_state: dict[str, Any] | None) -> str:
    """Render the Hybrid Multi-Horizon Capability Envelope as a clean Markdown block for `power-curve.md` & `dna.md`."""
    if not isinstance(cap_state, dict):
        return ""
    pk = cap_state.get("peak_potential") or {}
    pr = cap_state.get("deterministic_prior") or {}
    wa = cap_state.get("working_anchor") or {}
    det = cap_state.get("detraining") or {}
    sef = cap_state.get("submax_ef") or {}

    if not cap_state.get("active_cp_w") and not pk.get("peak_cp_w"):
        return ""

    pk_cp = f"`{pk['peak_cp_w']} W`" if pk.get("peak_cp_w") else "`—`"
    pk_wp = f"`{pk['peak_w_prime_kj']} kJ`" if pk.get("peak_w_prime_kj") is not None else "`—`"
    pk_meta = f"{pk.get('peak_date') or '—'} ({pk.get('peak_window') or '—'})"

    pr_cp = f"`{pr['prior_cp_w']} W`" if pr.get("prior_cp_w") else "`—`"
    pr_band = f"`{pr.get('floor_w') or '—'} – {pr.get('ceiling_w') or '—'} W` (±{pr.get('sigma_w') or '—'} W)" if pr.get("prior_cp_w") else "—"
    pr_meta = f"{pr.get('confidence') or 'low'} · `{pr.get('evidence_state') or 'uncalibrated'}`"

    act_cp = f"`{cap_state['active_cp_w']} W`" if cap_state.get("active_cp_w") else "`—`"
    act_wp = f"`{cap_state['active_w_prime_kj']} kJ`" if cap_state.get("active_w_prime_kj") is not None else "`—`"
    exp_s = f" · expires `{wa['expires_date']}`" if wa.get("expires_date") else ""
    act_meta = f"`{cap_state.get('active_source') or '—'}`{exp_s}"

    r_det = det.get("r_detrain")
    det_txt = (
        f"R = `{r_det:.3f}` (Fast `-{float(det.get('loss_fast') or 0)*100:.1f}%`, "
        f"Struct `-{float(det.get('loss_struct') or 0)*100:.1f}%`, "
        f"Long `-{float(det.get('loss_long') or 0)*100:.1f}%` · `{det.get('days_since_max') or 0} d` since verified max)"
        if r_det is not None else "—"
    )
    ef_txt = (
        f"Ratio `{sef['ef_ratio']:.3f}` (`{sef.get('method') or 'bin'}`, n_eff=`{sef.get('n_eff')}`)"
        if sef.get("ef_ratio") is not None else "No clean matched submax EF"
    )
    if sef.get("confounder_tags"):
        ef_txt += " · Confounders: `" + ", ".join(sef["confounder_tags"]) + "`"

    lines = [
        "### Capability Envelope (Hybrid Multi-Horizon)",
        "",
        "| Tier | CP / W' | Band / Retention | Status & Provenance |",
        "|---|---|---|---|",
        f"| **Peak Potential (Ceiling)** | {pk_cp} / {pk_wp} | Career: `{pk.get('career_cp_w') or '—'} W` | {pk_meta} |",
        f"| **Deterministic Prior** | {pr_cp} | {pr_band} | {pr_meta} |",
        f"| **Active Working Anchor** | {act_cp} / {act_wp} | Phys Floor 42d: `{pr.get('cp_phys_floor_42d') or '—'} W` | {act_meta} |",
        "",
        f"- **3-Pool Detraining:** {det_txt}",
        f"- **Submax EF / LSCT:** {ef_txt}",
    ]
    if wa.get("note"):
        lines.append(f"- **Calibration Note:** {wa['note']}")
    if cap_state.get("status_banner"):
        lines.append(f"- **Alert:** {cap_state['status_banner']}")
    return "\n".join(lines)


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

    curves = aggregate_epoch_curves(activities, today=ref_today, profile=prof, cal_items=cal_items)
    mmp_90d = {lbl: curves["fresh"][lbl]["90d"] for lbl, _ in COACH_DURATIONS if curves["fresh"][lbl].get("90d")}
    prov_90d = (curves.get("epoch_provenance") or {}).get("90d") or {}
    run_90d = {
        d_lbl: {"sec_per_km": curves["run_splits"][d_lbl]["90d"][0], "fmt": curves["run_splits"][d_lbl]["90d"][1]}
        for d_lbl, _ in RUN_SPLIT_DISTANCES
        if curves["run_splits"][d_lbl].get("90d")
    }

    cp_model = solve_cp_w_prime(mmp_90d, provenance=prov_90d if prov_90d else None, hr_max=prof.get("hr_max"))
    cs_model = solve_cs_d_prime(run_90d)

    capability_state = compute_capability_state(
        activities=activities,
        curves=curves,
        profile=prof,
        readiness_rows=readiness_rows,
        cal_items=cal_items,
        cp_model_90d=cp_model,
        today=ref_today,
    )
    strength_summary = compute_strength_e1rm_trends(activities, today=ref_today)

    has_cycling_anchor = bool(
        capability_state.get("active_cp_w")
        or cp_model["valid"]
        or prof.get("working_cp_w")
        or prof.get("cp_w")
        or prof.get("has_explicit_ftp")
        or mmp_90d
    )
    eff_cp = (
        capability_state["active_cp_w"]
        if capability_state.get("active_cp_w")
        else (
            cp_model["cp_w"]
            if cp_model["valid"] and cp_model["cp_w"]
            else ((prof.get("cp_w") or prof.get("ftp_w") or 275) if has_cycling_anchor else None)
        )
    )
    eff_wp_j = (
        round(float(capability_state["active_w_prime_kj"]) * 1000.0)
        if capability_state.get("active_w_prime_kj")
        else (
            cp_model["w_prime_j"]
            if cp_model["valid"] and cp_model["w_prime_j"]
            else ((prof["w_prime_kj"] * 1000.0) if (has_cycling_anchor and prof.get("w_prime_kj")) else None)
        )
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
        "capability_state": capability_state,
        "strength_summary": strength_summary,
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
            la_bits.append(f"Alt {la.get('elev_avg_m')}m (-{la['hypoxia_loss_pct']}% Townsend hypoxia)")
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
