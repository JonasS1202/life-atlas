"""Deterministic workout DSL parser, ZWO XML compiler, and coach context/macro-plan extractors.

Pure Python 3 standard library only. Extracted from `atlas_hook.py` in v1.9.0 so hook
startup stays lean (`< 25 ms` on fast-path turns) while CLI and tests share one canonical parser.
"""
import datetime as dt
import hashlib
import json
import os
import re

from atlas_lib import coach_connectors, coach_engine, graph_engine, health_engine

HEAD_BYTES = 16_000
_CAD_SUFFIX_RE = re.compile(r"(?:\s*@?\s*(\d{2,3}(?:\s*[-–]\s*\d{2,3})?)\s*rpm)\s*$", re.I)


def _clean_md_inline(text):
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", str(text or ""))
    text = text.replace("**", "").replace("`", "").strip()
    return re.sub(r"\s*:\s*$", "", text).strip()


def _zone_class(p):
    """Map decimal power factor (e.g. 0.70, 1.02) to Z1..Z6."""
    if p < 0.56:
        return "z1"
    if p <= 0.75:
        return "z2"
    if p <= 0.90:
        return "z3"
    if p <= 1.05:
        return "z4"
    if p <= 1.20:
        return "z5"
    return "z6"


def _norm_pwr(raw_val, default=0.70, ftp_watts=275):
    """Parse percentage ('75%', '102'), watts ('388W'), or decimal ('0.75', '1.02') into a float factor."""
    if raw_val is None or raw_val == "":
        return default
    s = str(raw_val).replace(",", ".").strip()
    is_watts = s.lower().endswith("w")
    num_s = s[:-1].strip() if (is_watts or s.endswith("%")) else s
    try:
        v = float(num_s)
    except ValueError:
        return default
    if is_watts:
        return round(v / max(80.0, float(ftp_watts or 275)), 4)
    return round(v / 100.0, 4) if v > 3.0 else round(v, 4)


def _dur_sec(val_str, unit_str="m"):
    try:
        v = float(str(val_str).replace(",", ".").strip())
    except ValueError:
        return 0
    u = (unit_str or "m").lower()
    if u.startswith("h"):
        return int(round(v * 3600))
    if u.startswith("s"):
        return int(round(v))
    return int(round(v * 60))


def _norm_cad(raw_val):
    """Parse cadence token ('90', '90rpm', '65-70', '105-115rpm') into (low_int, high_int) or (None, None)."""
    if raw_val is None or raw_val == "":
        return None, None
    s = re.sub(r"rpm$", "", str(raw_val).strip(), flags=re.I).strip()
    m = re.match(r"^(\d{2,3})(?:\s*[-–]\s*(\d{2,3}))?$", s)
    if not m:
        return None, None
    lo = max(30, min(200, int(m.group(1))))
    hi = max(30, min(200, int(m.group(2)))) if m.group(2) else lo
    if lo > hi:
        lo, hi = hi, lo
    return lo, hi


def _strip_cad_suffix(text):
    """Strip an optional trailing cadence target (`@90rpm`, `65-70rpm`) from a DSL token."""
    s = str(text or "").strip()
    m = _CAD_SUFFIX_RE.search(s)
    if not m:
        return s, None, None
    lo, hi = _norm_cad(m.group(1))
    return s[:m.start()].strip(), lo, hi


def _fmt_cad(lo, hi):
    if lo is None:
        return ""
    if hi is None or int(lo) == int(hi):
        return f"{int(lo)} rpm"
    return f"{int(lo)}–{int(hi)} rpm"


def _cad_xml_attrs(lo, hi):
    """Format ZWO cadence XML attributes (`Cadence` for exact target, `CadenceLow`/`CadenceHigh` for range)."""
    if lo is None:
        return ""
    lo_i = int(lo)
    hi_i = int(hi) if hi is not None else lo_i
    if lo_i == hi_i:
        return f' Cadence="{lo_i}"'
    return f' CadenceLow="{lo_i}" CadenceHigh="{hi_i}"'


def parse_workout_spec(what_text, subkind="cycling", ftp_watts=275, sport=None):
    """Deterministically parse a workout description into structured segments and visual blocks (0 LLM tokens).

    Supports both full DSL specs in parentheses:
      `Threshold 4x8m (90m | 15m WU 55-75%, 4x 8m@102% / 4m@55%, 19m Z2@68%, 10m CD 65-50%)`
    and shorthand descriptions:
      `90m SweetSpot (2x20m)` or `120m Zone 2 @ 70%`
    """
    if sport:
        subkind = sport
    raw = str(what_text or "").strip()
    clean_raw = re.sub(r"\s*\[(?:strava|feedback):[^\]]+\].*$", "", raw, flags=re.I)
    clean_raw = re.sub(r"\s*[—–-]\s*Done:.*$", "", clean_raw, flags=re.I).strip()

    total_min = None
    m_tot = re.search(r"\b(\d+)\s*(?:m|min)\b", clean_raw, re.I)
    if m_tot:
        total_min = int(m_tot.group(1))
    else:
        m_hr = re.search(r"\b(\d+(?:[.,]\d+)?)\s*h\b", clean_raw, re.I)
        if m_hr:
            total_min = int(round(float(m_hr.group(1).replace(",", ".")) * 60))

    title = clean_raw
    spec_body = ""
    m_pipe = re.search(r"\(((?:[^()]|\([^()]*\))*\|(?:[^()]|\([^()]*\))*)\)", clean_raw)
    if m_pipe:
        title = (clean_raw[:m_pipe.start()] + clean_raw[m_pipe.end():]).strip()
        parts = m_pipe.group(1).split("|", 1)
        m_pipe_dur = re.search(r"(\d+)\s*(?:m|min)\b", parts[0], re.I)
        if m_pipe_dur:
            total_min = int(m_pipe_dur.group(1))
        spec_body = parts[1].strip()
    else:
        if "|" in clean_raw:
            left, right = clean_raw.split("|", 1)
            if re.search(r"\d+\s*(?:m|min|s|x)\b", right, re.I):
                title = left.strip(" ()")
                spec_body = right.strip(" ()")
        elif re.search(r"\b\d+\s*[x×]\s*(?:\(|\d)|\b\d+\s*(?:m|min|s)\s*(?:wu|cd|@|z[1-5])", clean_raw, re.I):
            spec_body = clean_raw

    segments = []
    unparsed_tokens = []
    if spec_body:
        tokens = [t.strip() for t in re.split(r"[,;]+", spec_body) if t.strip()]
        for tok in tokens:
            _cad_opt = r"(?:\s*@?\s*(\d{2,3}(?:\s*[-–]\s*\d{2,3})?)\s*rpm)?"
            m_nset = re.match(
                r"^(\d+)\s*[x×]\s*\(\s*(\d+)\s*[x×]\s*(\d+(?:[.,]\d+)?)\s*(m|min|s)?\s*(?:@\s*(\d+(?:[.,]\d+)?\s*[wW%]?))?" + _cad_opt
                + r"(?:\s*(?:/|with|rest|pause)\s*(\d+(?:[.,]\d+)?)\s*(m|min|s)?\s*(?:@\s*(\d+(?:[.,]\d+)?\s*[wW%]?))?" + _cad_opt + r")?\s*\)"
                + r"(?:\s*(?:/|rest|pause)\s*(\d+(?:[.,]\d+)?)\s*(m|min|s)?\s*(?:@\s*(\d+(?:[.,]\d+)?\s*[wW%]?))?" + _cad_opt + r")?$",
                tok, re.I
            )
            if not m_nset:
                m_nset = re.match(
                    r"^(\d+)\s*[x×]\s*(\d+)\s*[x×]\s*(\d+(?:[.,]\d+)?)\s*(m|min|s)?\s*(?:@\s*(\d+(?:[.,]\d+)?\s*[wW%]?))?" + _cad_opt
                    + r"(?:\s*(?:/|with|rest|pause)\s*(\d+(?:[.,]\d+)?)\s*(m|min|s)?\s*(?:@\s*(\d+(?:[.,]\d+)?\s*[wW%]?))?" + _cad_opt + r")?"
                    + r"(?:\s*(?:/|rest|pause)\s*(\d+(?:[.,]\d+)?)\s*(m|min|s)?\s*(?:@\s*(\d+(?:[.,]\d+)?\s*[wW%]?))?" + _cad_opt + r")?$",
                    tok, re.I
                )
            if m_nset:
                n_sets = max(1, int(m_nset.group(1)))
                rep = max(1, int(m_nset.group(2)))
                on_sec = _dur_sec(m_nset.group(3), m_nset.group(4) or "s")
                on_p = _norm_pwr(m_nset.group(5), 1.15, ftp_watts=ftp_watts)
                on_cl, on_ch = _norm_cad(m_nset.group(6))
                off_sec = _dur_sec(m_nset.group(7), m_nset.group(8) or "s") if m_nset.group(7) else max(15, int(round(on_sec * 0.5)))
                off_p = _norm_pwr(m_nset.group(9), 0.60, ftp_watts=ftp_watts)
                off_cl, off_ch = _norm_cad(m_nset.group(10))
                set_rest_sec = _dur_sec(m_nset.group(11), m_nset.group(12) or "m") if m_nset.group(11) else 240
                set_rest_p = _norm_pwr(m_nset.group(13), 0.50, ftp_watts=ftp_watts)
                sr_cl, sr_ch = _norm_cad(m_nset.group(14))
                iv_lbl = (
                    f"{rep}× {on_sec // 60 if on_sec >= 60 else str(on_sec) + 's'}"
                    f"{'m' if on_sec >= 60 else ''} @ {int(round(on_p * 100))}% / "
                    f"{off_sec // 60 if off_sec >= 60 else str(off_sec) + 's'}"
                    f"{'m' if off_sec >= 60 else ''} @ {int(round(off_p * 100))}%"
                )
                for s_idx in range(n_sets):
                    seg_iv = {
                        "type": "intervals", "repeat": rep, "on_sec": on_sec, "off_sec": off_sec,
                        "on_p": on_p, "off_p": off_p, "label": iv_lbl,
                    }
                    if on_cl is not None:
                        seg_iv["on_cad_low"], seg_iv["on_cad_high"] = on_cl, on_ch
                    if off_cl is not None:
                        seg_iv["off_cad_low"], seg_iv["off_cad_high"] = off_cl, off_ch
                    segments.append(seg_iv)
                    if s_idx < n_sets - 1 and set_rest_sec > 0:
                        seg_sr = {
                            "type": "steady", "sec": set_rest_sec, "p": set_rest_p,
                            "label": f"{set_rest_sec // 60}m Rest @ {int(round(set_rest_p * 100))}%",
                        }
                        if sr_cl is not None:
                            seg_sr["cad_low"], seg_sr["cad_high"] = sr_cl, sr_ch
                        segments.append(seg_sr)
                continue

            m_cmp = re.match(
                r"^(\d+)\s*[x×]\s*\(([^()]+)\)(?:\s*(?:/|rest|pause)\s*(\d+(?:[.,]\d+)?)\s*(m|min|s)?\s*(?:@\s*(\d+(?:[.,]\d+)?\s*[wW%]?))?" + _cad_opt + r")?$",
                tok, re.I
            )
            if m_cmp:
                rep = int(m_cmp.group(1))
                inner = m_cmp.group(2)
                raw_stages = [st.strip() for st in re.split(r"(?:\+|->|→)", inner) if st.strip()]
                stages = []
                for st_s in raw_stages:
                    st_clean, st_cl, st_ch = _strip_cad_suffix(st_s)
                    m_st_part = re.match(
                        r"^(\d+(?:[.,]\d+)?)\s*(m|min|s)?\s*(?:@\s*(\d+(?:[.,]\d+)?\s*[wW%]?))?$",
                        st_clean, re.I
                    )
                    if m_st_part:
                        s_sec = _dur_sec(m_st_part.group(1), m_st_part.group(2) or "m")
                        s_p = _norm_pwr(m_st_part.group(3), 1.15, ftp_watts=ftp_watts)
                        if s_sec > 0:
                            stg_d = {"sec": s_sec, "p": s_p}
                            if st_cl is not None:
                                stg_d["cad_low"], stg_d["cad_high"] = st_cl, st_ch
                            stages.append(stg_d)
                if stages:
                    off_sec = _dur_sec(m_cmp.group(3), m_cmp.group(4) or "m") if m_cmp.group(3) else 240
                    off_p = _norm_pwr(m_cmp.group(5), 0.50, ftp_watts=ftp_watts)
                    off_cl, off_ch = _norm_cad(m_cmp.group(6))
                    stg_lbl = "+".join(f"{st['sec']}s@{int(round(st['p']*100))}%" for st in stages)
                    seg_cmp = {
                        "type": "compound_intervals", "repeat": rep, "stages": stages,
                        "off_sec": off_sec, "off_p": off_p,
                        "label": f"{rep}× ({stg_lbl}) / {off_sec // 60}m@{int(round(off_p * 100))}%",
                    }
                    if off_cl is not None:
                        seg_cmp["off_cad_low"], seg_cmp["off_cad_high"] = off_cl, off_ch
                    segments.append(seg_cmp)
                    continue

            tok_nocad, tok_cl, tok_ch = _strip_cad_suffix(tok)
            m_wu = re.match(
                r"^(\d+(?:[.,]\d+)?)\s*(m|min|s|h)?\s*(?:wu|warm-?up)\s*(?:@\s*)?(\d+(?:[.,]\d+)?\s*[wW%]?)?\s*(?:[-–>to/]+\s*(\d+(?:[.,]\d+)?\s*[wW%]?))?$",
                tok_nocad, re.I
            )
            if m_wu:
                sec = _dur_sec(m_wu.group(1), m_wu.group(2) or "m")
                p_low = _norm_pwr(m_wu.group(3), 0.50, ftp_watts=ftp_watts)
                p_high = _norm_pwr(m_wu.group(4), 0.75, ftp_watts=ftp_watts)
                cad_s = f" · {_fmt_cad(tok_cl, tok_ch)}" if tok_cl is not None else ""
                seg = {"type": "warmup", "sec": sec, "p_low": p_low, "p_high": p_high,
                       "label": f"{sec // 60}m WU {int(round(p_low * 100))}–{int(round(p_high * 100))}%{cad_s}"}
                if tok_cl is not None:
                    seg["cad_low"], seg["cad_high"] = tok_cl, tok_ch
                segments.append(seg)
                continue

            m_cd = re.match(
                r"^(\d+(?:[.,]\d+)?)\s*(m|min|s|h)?\s*(?:cd|cool-?down)\s*(?:@\s*)?(\d+(?:[.,]\d+)?\s*[wW%]?)?\s*(?:[-–>to/]+\s*(\d+(?:[.,]\d+)?\s*[wW%]?))?$",
                tok_nocad, re.I
            )
            if m_cd:
                sec = _dur_sec(m_cd.group(1), m_cd.group(2) or "m")
                p_low = _norm_pwr(m_cd.group(3), 0.65, ftp_watts=ftp_watts)
                p_high = _norm_pwr(m_cd.group(4), 0.50, ftp_watts=ftp_watts)
                cad_s = f" · {_fmt_cad(tok_cl, tok_ch)}" if tok_cl is not None else ""
                seg = {"type": "cooldown", "sec": sec, "p_low": p_low, "p_high": p_high,
                       "label": f"{sec // 60}m CD {int(round(p_low * 100))}–{int(round(p_high * 100))}%{cad_s}"}
                if tok_cl is not None:
                    seg["cad_low"], seg["cad_high"] = tok_cl, tok_ch
                segments.append(seg)
                continue

            m_iv = re.match(
                r"^(\d+)\s*[x×]\s*(\d+(?:[.,]\d+)?)\s*(m|min|s)?\s*(?:@\s*(\d+(?:[.,]\d+)?\s*[wW%]?))?" + _cad_opt
                + r"(?:\s*(?:/|\(|with|rest|pause)\s*(\d+(?:[.,]\d+)?)\s*(m|min|s)?\s*(?:@\s*(\d+(?:[.,]\d+)?\s*[wW%]?))?" + _cad_opt + r"\s*\)?)?$",
                tok, re.I
            )
            if m_iv:
                rep = int(m_iv.group(1))
                on_sec = _dur_sec(m_iv.group(2), m_iv.group(3) or "m")
                on_p = _norm_pwr(m_iv.group(4), 0.95 if on_sec >= 480 else 1.10, ftp_watts=ftp_watts)
                on_cl, on_ch = _norm_cad(m_iv.group(5))
                off_sec = _dur_sec(m_iv.group(6), m_iv.group(7) or "m") if m_iv.group(6) else max(60, int(round(on_sec * 0.5)))
                off_p = _norm_pwr(m_iv.group(8), 0.55, ftp_watts=ftp_watts)
                off_cl, off_ch = _norm_cad(m_iv.group(9))
                seg_iv = {
                    "type": "intervals", "repeat": rep, "on_sec": on_sec, "off_sec": off_sec,
                    "on_p": on_p, "off_p": off_p,
                    "label": f"{rep}× {on_sec // 60 if on_sec >= 60 else str(on_sec) + 's'}"
                             f"{'m' if on_sec >= 60 else ''} @ {int(round(on_p * 100))}% / "
                             f"{off_sec // 60 if off_sec >= 60 else str(off_sec) + 's'}"
                             f"{'m' if off_sec >= 60 else ''} @ {int(round(off_p * 100))}%"
                }
                if on_cl is not None:
                    seg_iv["on_cad_low"], seg_iv["on_cad_high"] = on_cl, on_ch
                if off_cl is not None:
                    seg_iv["off_cad_low"], seg_iv["off_cad_high"] = off_cl, off_ch
                segments.append(seg_iv)
                continue

            m_rmp = re.match(
                r"^(\d+(?:[.,]\d+)?)\s*(m|min|s)?\s*ramp\s*(?:@\s*)?(\d+(?:[.,]\d+)?\s*[wW%]?)\s*[-–>to/]+\s*(\d+(?:[.,]\d+)?\s*[wW%]?)$",
                tok_nocad, re.I
            )
            if m_rmp:
                sec = _dur_sec(m_rmp.group(1), m_rmp.group(2) or "m")
                p_low = _norm_pwr(m_rmp.group(3), 0.65, ftp_watts=ftp_watts)
                p_high = _norm_pwr(m_rmp.group(4), 0.95, ftp_watts=ftp_watts)
                cad_s = f" · {_fmt_cad(tok_cl, tok_ch)}" if tok_cl is not None else ""
                seg = {"type": "ramp", "sec": sec, "p_low": p_low, "p_high": p_high,
                       "label": f"{sec // 60}m Ramp {int(round(p_low * 100))}–{int(round(p_high * 100))}%{cad_s}"}
                if tok_cl is not None:
                    seg["cad_low"], seg["cad_high"] = tok_cl, tok_ch
                segments.append(seg)
                continue

            m_fr = re.match(r"^(\d+(?:[.,]\d+)?)\s*(m|min|s|h)?\s*(?:free|freeride)$", tok_nocad, re.I)
            if m_fr:
                sec = _dur_sec(m_fr.group(1), m_fr.group(2) or "m")
                cad_s = f" · {_fmt_cad(tok_cl, tok_ch)}" if tok_cl is not None else ""
                seg = {"type": "freeride", "sec": sec, "label": f"{sec // 60}m FreeRide{cad_s}"}
                if tok_cl is not None:
                    seg["cad_low"], seg["cad_high"] = tok_cl, tok_ch
                segments.append(seg)
                continue

            m_st = re.match(
                r"^(\d+(?:[.,]\d+)?)\s*(m|min|s|h)?\s*(?:[A-Za-z0-9_-]+\s*)?(?:@\s*(\d+(?:[.,]\d+)?\s*[wW%]?))?$",
                tok_nocad, re.I
            )
            if m_st:
                sec = _dur_sec(m_st.group(1), m_st.group(2) or "m")
                low_tok = tok_nocad.lower()
                def_p = 0.52 if "z1" in low_tok else (0.88 if ("z3" in low_tok or "ss" in low_tok or "tempo" in low_tok)
                        else (1.00 if "z4" in low_tok else (1.12 if "z5" in low_tok else 0.68)))
                p = _norm_pwr(m_st.group(3), def_p, ftp_watts=ftp_watts)
                cad_s = f" · {_fmt_cad(tok_cl, tok_ch)}" if tok_cl is not None else ""
                seg = {"type": "steady", "sec": sec, "p": p,
                       "label": f"{sec // 60}m @ {int(round(p * 100))}%{cad_s}"}
                if tok_cl is not None:
                    seg["cad_low"], seg["cad_high"] = tok_cl, tok_ch
                segments.append(seg)
                continue

            unparsed_tokens.append(tok)

    if not segments and subkind == "cycling" and total_min and total_min >= 20:
        low_c = clean_raw.lower()
        m_sh_iv = re.search(r"\b(\d+)\s*[x×]\s*(\d+)\s*(m|min|s)?(?:\s*@\s*(\d+(?:[.,]\d+)?)\s*%?)?", clean_raw, re.I)
        wu_sec = min(900, max(300, int(total_min * 60 * 0.15)))
        cd_sec = min(600, max(300, int(total_min * 60 * 0.10)))
        segments.append({"type": "warmup", "sec": wu_sec, "p_low": 0.52, "p_high": 0.72,
                         "label": f"{wu_sec // 60}m WU 52–72%"})
        used = wu_sec + cd_sec
        if m_sh_iv:
            rep = int(m_sh_iv.group(1))
            on_sec = _dur_sec(m_sh_iv.group(2), m_sh_iv.group(3) or "m")
            def_iv_p = 0.90 if ("sweet" in low_c or "ss" in low_c or on_sec >= 900) else (1.00 if on_sec >= 420 else 1.12)
            on_p = _norm_pwr(m_sh_iv.group(4), def_iv_p)
            off_sec = max(60, min(300, int(round(on_sec * 0.4))))
            segments.append({"type": "intervals", "repeat": rep, "on_sec": on_sec, "off_sec": off_sec,
                             "on_p": on_p, "off_p": 0.55,
                             "label": f"{rep}× {on_sec // 60}m @ {int(round(on_p * 100))}% / {off_sec // 60}m @ 55%"})
            used += rep * (on_sec + off_sec)
        rem = max(0, total_min * 60 - used)
        if rem >= 60:
            base_p = 0.55 if ("rec" in low_c or "z1" in low_c or "locker" in low_c) else 0.68
            segments.append({"type": "steady", "sec": rem, "p": base_p,
                             "label": f"{rem // 60}m Z2 @ {int(round(base_p * 100))}%"})
        segments.append({"type": "cooldown", "sec": cd_sec, "p_low": 0.65, "p_high": 0.50,
                         "label": f"{cd_sec // 60}m CD 65–50%"})

    visual_blocks = []
    calc_sec = 0
    for seg in segments:
        st = seg["type"]
        if st in ("warmup", "cooldown", "ramp"):
            calc_sec += seg["sec"]
            mid_p = round((seg["p_low"] + seg["p_high"]) / 2.0, 2)
            vb = {"min": round(seg["sec"] / 60.0, 1), "pct": int(round(mid_p * 100)),
                  "zone": _zone_class(mid_p), "label": seg["label"]}
            if seg.get("cad_low") is not None:
                vb["cadence"] = _fmt_cad(seg["cad_low"], seg.get("cad_high"))
            visual_blocks.append(vb)
        elif st == "intervals":
            on_cs = _fmt_cad(seg.get("on_cad_low"), seg.get("on_cad_high"))
            off_cs = _fmt_cad(seg.get("off_cad_low"), seg.get("off_cad_high"))
            for _ in range(seg["repeat"]):
                calc_sec += seg["on_sec"] + seg["off_sec"]
                vb_on = {"min": round(seg["on_sec"] / 60.0, 1), "pct": int(round(seg["on_p"] * 100)),
                         "zone": _zone_class(seg["on_p"]),
                         "label": f"ON {int(round(seg['on_p'] * 100))}%{(' · ' + on_cs) if on_cs else ''}"}
                if on_cs:
                    vb_on["cadence"] = on_cs
                visual_blocks.append(vb_on)
                vb_off = {"min": round(seg["off_sec"] / 60.0, 1), "pct": int(round(seg["off_p"] * 100)),
                          "zone": _zone_class(seg["off_p"]),
                          "label": f"OFF {int(round(seg['off_p'] * 100))}%{(' · ' + off_cs) if off_cs else ''}"}
                if off_cs:
                    vb_off["cadence"] = off_cs
                visual_blocks.append(vb_off)
        elif st == "compound_intervals":
            off_cs = _fmt_cad(seg.get("off_cad_low"), seg.get("off_cad_high"))
            for r_i in range(seg["repeat"]):
                for stg in seg.get("stages") or []:
                    calc_sec += stg["sec"]
                    stg_cs = _fmt_cad(stg.get("cad_low"), stg.get("cad_high"))
                    vb_s = {"min": round(stg["sec"] / 60.0, 1), "pct": int(round(stg["p"] * 100)),
                            "zone": _zone_class(stg["p"]),
                            "label": f"ON {int(round(stg['p'] * 100))}%{(' · ' + stg_cs) if stg_cs else ''}"}
                    if stg_cs:
                        vb_s["cadence"] = stg_cs
                    visual_blocks.append(vb_s)
                if seg.get("off_sec") and r_i < seg["repeat"] - 1:
                    calc_sec += seg["off_sec"]
                    vb_o = {"min": round(seg["off_sec"] / 60.0, 1), "pct": int(round(seg["off_p"] * 100)),
                            "zone": _zone_class(seg["off_p"]),
                            "label": f"OFF {int(round(seg['off_p'] * 100))}%{(' · ' + off_cs) if off_cs else ''}"}
                    if off_cs:
                        vb_o["cadence"] = off_cs
                    visual_blocks.append(vb_o)
        elif st == "freeride":
            calc_sec += seg["sec"]
            vb = {"min": round(seg["sec"] / 60.0, 1), "pct": 68, "zone": "z2", "label": seg["label"]}
            if seg.get("cad_low") is not None:
                vb["cadence"] = _fmt_cad(seg["cad_low"], seg.get("cad_high"))
            visual_blocks.append(vb)
        else:
            calc_sec += seg["sec"]
            vb = {"min": round(seg["sec"] / 60.0, 1), "pct": int(round(seg["p"] * 100)),
                  "zone": _zone_class(seg["p"]), "label": seg["label"]}
            if seg.get("cad_low") is not None:
                vb["cadence"] = _fmt_cad(seg["cad_low"], seg.get("cad_high"))
            visual_blocks.append(vb)

    if calc_sec > 0 and not total_min:
        total_min = int(round(calc_sec / 60.0))

    return {
        "title": title or clean_raw,
        "raw": clean_raw,
        "total_min": total_min or 0,
        "segments": segments,
        "visual_blocks": visual_blocks,
        "has_structure": bool(segments),
        "has_intervals": bool(segments),
        "unparsed_tokens": unparsed_tokens,
    }


def _xml_esc(s):
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&apos;"))


def compile_zwo_xml(spec_or_title, description="", parsed_spec=None, date_str="", ftp_watts=275, ftp=None, author="Atlas Coach"):
    """Compile a parsed workout spec into valid Zwift/Hammerhead .zwo XML with explicit decimal power factors."""
    if isinstance(spec_or_title, dict):
        parsed_spec = spec_or_title
        title = parsed_spec.get("title") or "Atlas Workout"
        if date_str:
            title = f"{date_str} · {title}"
        description = parsed_spec.get("raw") or title
    else:
        title = str(spec_or_title or "Atlas Workout")
        parsed_spec = parsed_spec or {}
    eff_ftp = ftp if ftp is not None else ftp_watts
    segs = parsed_spec.get("segments") or []
    if not segs:
        return ""
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<workout_file>",
        f"  <author>{_xml_esc(author)}</author>",
        f"  <name>{_xml_esc(title)}</name>",
        f"  <description>{_xml_esc(description)} (FTP reference: {eff_ftp}W)</description>",
        "  <sportType>bike</sportType>",
        "  <tags>",
        '    <tag name="AtlasCoach"/>',
        "  </tags>",
        "  <workout>",
    ]
    for s in segs:
        t = s["type"]
        cad_attr = _cad_xml_attrs(s.get("cad_low"), s.get("cad_high"))
        if t == "warmup":
            lines.append(f'    <Warmup Duration="{int(s["sec"])}" PowerLow="{s["p_low"]:.2f}" PowerHigh="{s["p_high"]:.2f}"{cad_attr}/>')
        elif t == "cooldown":
            lines.append(f'    <Cooldown Duration="{int(s["sec"])}" PowerLow="{s["p_low"]:.2f}" PowerHigh="{s["p_high"]:.2f}"{cad_attr}/>')
        elif t == "ramp":
            lines.append(f'    <Ramp Duration="{int(s["sec"])}" PowerLow="{s["p_low"]:.2f}" PowerHigh="{s["p_high"]:.2f}"{cad_attr}/>')
        elif t == "intervals":
            on_cl, on_ch = s.get("on_cad_low"), s.get("on_cad_high")
            off_cl, off_ch = s.get("off_cad_low"), s.get("off_cad_high")
            if on_cl is None and off_cl is None:
                lines.append(
                    f'    <IntervalsT Repeat="{int(s["repeat"])}" OnDuration="{int(s["on_sec"])}" '
                    f'OffDuration="{int(s["off_sec"])}" OnPower="{s["on_p"]:.2f}" OffPower="{s["off_p"]:.2f}"/>'
                )
            elif on_cl is not None and on_cl == on_ch and off_cl == on_cl and off_ch == on_ch:
                lines.append(
                    f'    <IntervalsT Repeat="{int(s["repeat"])}" OnDuration="{int(s["on_sec"])}" '
                    f'OffDuration="{int(s["off_sec"])}" OnPower="{s["on_p"]:.2f}" OffPower="{s["off_p"]:.2f}" Cadence="{int(on_cl)}"/>'
                )
            else:
                on_ca = _cad_xml_attrs(on_cl, on_ch)
                off_ca = _cad_xml_attrs(off_cl, off_ch)
                for _ in range(int(s["repeat"])):
                    lines.append(f'    <SteadyState Duration="{int(s["on_sec"])}" Power="{s["on_p"]:.2f}"{on_ca}/>')
                    lines.append(f'    <SteadyState Duration="{int(s["off_sec"])}" Power="{s["off_p"]:.2f}"{off_ca}/>')
        elif t == "compound_intervals":
            off_ca = _cad_xml_attrs(s.get("off_cad_low"), s.get("off_cad_high"))
            for r_i in range(int(s["repeat"])):
                for stg in s.get("stages") or []:
                    stg_ca = _cad_xml_attrs(stg.get("cad_low"), stg.get("cad_high"))
                    lines.append(f'    <SteadyState Duration="{int(stg["sec"])}" Power="{stg["p"]:.2f}"{stg_ca}/>')
                if s.get("off_sec") and r_i < int(s["repeat"]) - 1:
                    lines.append(f'    <SteadyState Duration="{int(s["off_sec"])}" Power="{s["off_p"]:.2f}"{off_ca}/>')
        elif t == "freeride":
            lines.append(f'    <FreeRide Duration="{int(s["sec"])}" FlatRoad="1"{cad_attr}/>')
        else:
            lines.append(f'    <SteadyState Duration="{int(s["sec"])}" Power="{s["p"]:.2f}"{cad_attr}/>')
    lines += ["  </workout>", "</workout_file>\n"]
    return "\n".join(lines)


def compute_goals_hash(cal_items=None):
    """Short deterministic hash of open [goal] and multi-day [blocked] items in the calendar."""
    anchors = []
    for it in cal_items or []:
        if it.get("status") != "open" or it.get("delta", 0) < 0:
            continue
        if it.get("kind") == "goal":
            anchors.append(f"G:{it['start']}:{it.get('subkind','')}:{it['what']}")
        elif it.get("kind") == "blocked" and (it["end"] - it["start"]).days >= 2:
            anchors.append(f"B:{it['start']}..{it['end']}:{it['what']}")
    if not anchors:
        return "none"
    return hashlib.sha1("\n".join(sorted(anchors)).encode("utf-8")).hexdigest()[:8]


def parse_macro_plan(brain, cal_items=None):
    """Parse brain/coach/macro-plan.md and evaluate its freshness (>14d or goal/blocker drift)."""
    today = dt.date.today()
    _iso_yr, iso_kw, _ = today.isocalendar()
    macro_path = os.path.join(brain, "coach", "macro-plan.md")
    cur_hash = compute_goals_hash(cal_items)
    res = {
        "exists": os.path.isfile(macro_path),
        "updated": "1970-01-01",
        "age_days": 999,
        "active_phase": "Uninitialized",
        "goals_hash": "none",
        "current_goals_hash": cur_hash,
        "status": "STALE",
        "stale": True,
        "stale_reason": "macro-plan.md not initialized yet",
        "current_week": None,
        "next_week": None,
        "weeks": [],
    }
    if not res["exists"]:
        return res
    try:
        with open(macro_path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return res

    fm = graph_engine.parse_frontmatter(text)
    upd_str = str(fm.get("updated") or "1970-01-01").strip()
    res["updated"] = upd_str
    res["active_phase"] = str(fm.get("active_phase") or "Base").strip()
    res["goals_hash"] = str(fm.get("goals_hash") or "none").strip()
    try:
        upd_d = dt.date.fromisoformat(upd_str[:10])
        res["age_days"] = (today - upd_d).days
    except ValueError:
        res["age_days"] = 999

    weeks = []
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("|") or s.count("|") < 5:
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        c0 = cells[0].lower()
        if c0 in ("kw", "---") or set(c0) <= {"-", ":"} or "run `/atlas-coach`" in c0:
            continue
        m_kw = re.search(r"\b(\d{1,2})\b", cells[0])
        if not m_kw:
            continue
        kw_num = int(m_kw.group(1))
        row = {
            "kw": kw_num,
            "monday": cells[1] if len(cells) > 1 else "",
            "range": cells[1] if len(cells) > 1 else "",
            "phase": _clean_md_inline(cells[2]) if len(cells) > 2 else "",
            "hours": _clean_md_inline(cells[3]) if len(cells) > 3 else "",
            "cycling": _clean_md_inline(cells[4]) if len(cells) > 4 else "",
            "stimulus": _clean_md_inline(cells[4]) if len(cells) > 4 else "",
            "running_strength": _clean_md_inline(cells[5]) if len(cells) > 5 else "",
            "notes": _clean_md_inline(cells[6] if len(cells) > 6 else (cells[5] if len(cells) > 5 else "")),
        }
        weeks.append(row)
        if kw_num == iso_kw and res["current_week"] is None:
            res["current_week"] = row
        elif kw_num == (iso_kw % 52) + 1 and res["next_week"] is None:
            res["next_week"] = row

    res["weeks"] = weeks
    if res["current_week"] and res["current_week"].get("phase"):
        res["active_phase"] = res["current_week"]["phase"]

    if upd_str == "1970-01-01":
        res["status"] = "STALE"
        res["stale"] = True
        res["stale_reason"] = "Macro plan not updated yet"
    elif res["age_days"] > 14:
        res["status"] = "STALE"
        res["stale"] = True
        res["stale_reason"] = f"Last updated {res['age_days']} days ago (> 14d cadence)"
    elif res["goals_hash"] not in ("none", "", cur_hash) or (cur_hash != "none" and res["goals_hash"] != cur_hash):
        res["status"] = "STALE"
        res["stale"] = True
        res["stale_reason"] = f"Calendar goals or blockers changed (hash {res['goals_hash']} -> {cur_hash})"
    elif not weeks:
        res["status"] = "STALE"
        res["stale"] = True
        res["stale_reason"] = "Macro plan has no weekly periodization rows yet"
    else:
        res["status"] = "OK"
        res["stale"] = False
        res["stale_reason"] = ""
    return res


def load_coach_state(brain):
    """Load Strava connection status, synced activities + feedback, and power/pace curves (0 LLM tokens)."""
    strava_env = os.path.join(brain, "_secrets", "strava.env")
    strava_connected = False
    if os.path.isfile(strava_env):
        try:
            with open(strava_env, encoding="utf-8", errors="replace") as fh:
                env_txt = fh.read()
            strava_connected = bool(
                re.search(r"(?m)^STRAVA_REFRESH_TOKEN\s*=\s*\S+", env_txt)
                or re.search(r"(?m)^STRAVA_ACCESS_TOKEN\s*=\s*\S+", env_txt)
            )
        except OSError:
            pass

    act_json_path = os.path.join(brain, "coach", "activities.json")
    data = {"updated": "", "activities": [], "power_curve": {}, "pace_curve": {}}
    if os.path.isfile(act_json_path):
        try:
            with open(act_json_path, encoding="utf-8", errors="replace") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                data.update(loaded)
            elif isinstance(loaded, list):
                data["activities"] = loaded
        except (OSError, ValueError):
            pass

    today = dt.date.today()
    cutoff_14d = (today - dt.timedelta(days=14)).isoformat()
    pending_feedback = []
    for a in sorted(data.get("activities") or [], key=lambda x: str(x.get("date", "")), reverse=True):
        if not isinstance(a, dict):
            continue
        d_str = str(a.get("date") or "")[:10]
        dur_min = int(a.get("duration_min") or round((a.get("moving_time") or 0) / 60.0))
        fb = str(a.get("feedback") or "").strip()
        if d_str >= cutoff_14d and dur_min >= 15 and (not fb or fb.lower() == "pending"):
            pending_feedback.append({
                "id": a.get("id"),
                "date": d_str,
                "name": a.get("name") or "Activity",
                "sport": a.get("sport") or "cycling",
                "duration_min": dur_min,
                "np_w": a.get("np_w") or a.get("np_watts") or a.get("avg_w") or 0,
                "avg_hr": a.get("avg_hr") or 0,
            })

    return {
        "strava_connected": strava_connected,
        "activities": data.get("activities") or [],
        "pending_feedback": pending_feedback,
        "power_curve": data.get("power_curve") or {},
        "pace_curve": data.get("pace_curve") or {},
    }


def extract_coach_context(brain, idx, cal_items=None, log_err_fn=None):
    """Extract athlete physiology metrics, training schedule, macro plan, Strava state & power curves (0 LLM tokens)."""
    metrics, macro_goals, schedule = [], [], ""
    seen_m, seen_g = set(), set()
    ftp_watts = 250

    def _add_m(label, val, icon=""):
        val = _clean_md_inline(val)
        if not val or val in ("—", "-") or label in seen_m:
            return
        seen_m.add(label)
        metrics.append({"label": label, "value": val, "icon": icon})

    def _add_g(title, detail="", cat="Macro-Goal", rel=""):
        title = _clean_md_inline(title)
        detail = _clean_md_inline(detail)
        if not title or title.lower() in seen_g:
            return
        seen_g.add(title.lower())
        macro_goals.append({"title": title, "detail": detail, "cat": cat, "rel": rel})

    sport_tags = {"radsport", "sport", "cycling", "running", "gesundheit", "health", "training", "fitness"}
    cand_rels = []
    prof_full = os.path.join(brain, "coach", "profile.md")
    prof_txt_full = ""
    prof_customized = False
    if os.path.isfile(prof_full):
        try:
            with open(prof_full, encoding="utf-8", errors="replace") as fh:
                prof_txt_full = fh.read(HEAD_BYTES)
            prof_customized = not coach_engine.is_untouched_skeleton_profile(prof_txt_full)
        except OSError:
            pass
    if prof_customized and "coach/profile.md" in idx:
        cand_rels.append("coach/profile.md")
    for rel, e in sorted(idx.items()):
        if rel in cand_rels or (rel == "coach/profile.md" and not prof_customized):
            continue
        tset = set(e.get("tags", []))
        if rel.startswith(("self/", "coach/")) or (tset & sport_tags) or any(w in rel.lower() for w in ("radsport", "sport", "training", "physiologie")):
            cand_rels.append(rel)
    if os.path.isfile(prof_full) and "coach/profile.md" not in cand_rels:
        cand_rels.append("coach/profile.md")

    for rel in cand_rels:
        full = os.path.join(brain, rel)
        try:
            with open(full, encoding="utf-8", errors="replace") as fh:
                text = fh.read(HEAD_BYTES)
        except OSError:
            continue
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("|") and s.count("|") >= 3:
                cells = [c.strip() for c in s.strip("|").split("|")]
                k_low = cells[0].lower()
                val = cells[1] if len(cells) > 1 else ""
                if "ftp" in k_low:
                    short_v = re.sub(r"\s*/\s*~?[\d,.]+\s*W/kg\s+auf.*$", ")", val)
                    _add_m("FTP", short_v, "⚡")
                    m_w = re.search(r"(\d{2,3})\s*W\b", short_v, re.I)
                    if m_w:
                        ftp_watts = int(m_w.group(1))
                elif "vo2max" in k_low:
                    _add_m("VO₂max", val, "🫁")
                elif "hauptsport" in k_low or "volumen" in k_low or "umfang" in k_low or "weekly time budget" in k_low:
                    _add_m("Volumen", val, "🚴")
                elif "all-out" in k_low or "peaks" in k_low or "mmp" in k_low:
                    _add_m("MMP Peaks", val.replace("\\|", "·"), "🔥")
                elif "krafttraining" in k_low or "hypertrophie" in k_low:
                    _add_m("Athletik & Kraft", val, "🏋️")
                elif "körpermaße" in k_low or "biometrie" in k_low or "height & weight" in k_low:
                    _add_m("Biometrie", val, "⚖️")
                elif "max hr" in k_low:
                    _add_m("Herzfrequenz", val, "❤️")
            if not schedule and re.search(r"\d{2}:\d{2}\s*[–-]\s*\d{2}:\d{2}.*(?:Rennrad|Cycling|Workout|Training|Weekday Window)", s, re.I):
                m_sch = re.search(r"(\d{2}:\d{2}\s*[–-]\s*\d{2}:\d{2})", s)
                if m_sch:
                    schedule = f"{m_sch.group(1)} Uhr (Mo–Fr)"
            elif not schedule and "Weekday Window" in s:
                m_sch = re.search(r"(\d{2}:\d{2}\s*[–-]\s*\d{2}:\d{2})", s)
                if m_sch:
                    schedule = f"{m_sch.group(1)} Uhr (Mo–Fr)"
            if "Chronotyp" in s and "Schlaf" in s:
                m_sl = re.search(r"(\d{2}:\d{2}\s*[–-]\s*\d{2}:\d{2})", s)
                if m_sl:
                    _add_m("Schlaf-Fenster", f"{m_sl.group(1)} Uhr", "🌙")
            if re.match(r"^(?:[-*]\s*)?(?:\*\*)?(?:Endurance|Strength|Ausdauer|Kraft|Hypertrophie|Primary\s+Goal|Prim[aä]rziel)[^:]{0,30}(?:\*\*)?:", s, re.I):
                parts = s.lstrip("-* ").split(":", 1)
                if len(parts) == 2:
                    _add_g(parts[0], parts[1], "Physiologie-Säule", rel)
            elif ("Events & Ziele" in text or "Goal Events" in text or "Race Goals" in text) and s.startswith("- **") and "Enge " not in s and "Indoor" not in s:
                _add_g("Ziel-Events & Wettkämpfe", s.lstrip("-* "), "Wettkämpfe", rel)

    macro = parse_macro_plan(brain, cal_items=cal_items)
    c_state = load_coach_state(brain)
    rdy_txt = ""
    rdy_full = os.path.join(brain, "coach", "readiness.md")
    if os.path.isfile(rdy_full):
        try:
            with open(rdy_full, encoding="utf-8", errors="replace") as fh:
                rdy_txt = fh.read(HEAD_BYTES)
        except OSError:
            pass
    dna_txt = ""
    dna_full = os.path.join(brain, "coach", "dna.md")
    if os.path.isfile(dna_full):
        try:
            with open(dna_full, encoding="utf-8", errors="replace") as fh:
                dna_txt = fh.read(HEAD_BYTES)
        except OSError:
            pass
    pb_txt = ""
    pb_full = os.path.join(brain, "coach", "playbook.md")
    if os.path.isfile(pb_full):
        try:
            with open(pb_full, encoding="utf-8", errors="replace") as fh:
                pb_txt = fh.read(HEAD_BYTES)
        except OSError:
            pass
    bio_store = health_engine.load_biometrics_store(brain)
    try:
        tel = coach_engine.build_coach_telemetry(
            profile_text=prof_txt_full,
            activities=c_state["activities"],
            readiness_text=rdy_txt,
            cal_items=cal_items,
            strava_connected=c_state["strava_connected"],
            fallback_ftp=ftp_watts,
            dna_text=dna_txt,
            playbook_text=pb_txt,
            macro_info=macro,
            biometrics_store=bio_store,
        )
        tel_compact = {k: v for k, v in tel.items() if k != "curves"}
        raw_pc = c_state["power_curve"]
        if isinstance(raw_pc, dict) and ("fresh" in raw_pc or "fatigued" in raw_pc):
            p_curve = raw_pc
        else:
            fresh_fmt = {
                dur: {ep: f"{w}W" for ep, w in (ep_map or {}).items() if w}
                for dur, ep_map in (tel["curves"].get("fresh") or {}).items()
                if any((ep_map or {}).values())
            }
            fatig_fmt = {
                dur: {ep: f"{w}W" for ep, w in (ep_map or {}).items() if w}
                for dur, ep_map in (tel["curves"].get("fatigued_1500kj") or {}).items()
                if any((ep_map or {}).values())
            }
            p_curve = {"fresh": fresh_fmt, "fatigued": fatig_fmt} if (fresh_fmt or fatig_fmt) else {}
        dur_tiers = tel["curves"].get("durability_tiers", {})
        s_curve = c_state["pace_curve"] or {
            d: {ep: pair[1] for ep, pair in ep_map.items()}
            for d, ep_map in (tel["curves"].get("run_splits") or {}).items()
            if ep_map
        }
        depth = tel["depth"]
    except Exception as exc:
        if log_err_fn:
            log_err_fn("coach.telemetry", exc)
        tel_compact = {}
        p_curve = c_state["power_curve"]
        dur_tiers = {}
        s_curve = c_state["pace_curve"]
        depth = "standard"

    return {
        "depth": depth,
        "metrics": metrics,
        "ftp_watts": ftp_watts,
        "macro_goals": macro_goals,
        "schedule": schedule,
        "macro": macro,
        "strava_connected": c_state["strava_connected"],
        "connectors": coach_connectors.connector_status_summary(brain),
        "pending_feedback": c_state["pending_feedback"],
        "power_curve": p_curve,
        "durability_tiers": dur_tiers,
        "pace_curve": s_curve,
        "activities_count": len(c_state["activities"]),
        "telemetry": tel_compact,
    }


COACH_RX_EXPLICIT = re.compile(r"(?i)(?:^|\s)/atlas-coach\b|\b(?:sport-?coach|atlas\s+coach)\b|^\s*coach\b")
COACH_RX_MACRO = re.compile(
    r"(?i)\b(?:makro-?plan\w*|macro\s*plan\w*|saison-?plan\w*|jahres-?plan\w*|periodisier\w*|"
    r"trainings-?phas\w*|saison-?ziel\w*|bis\s+zum\s+(?:giro|rennen|event|wettkampf))\b"
)
COACH_RX_PLAN14 = re.compile(
    r"(?i)\b(?:2-?wochen-?plan\w*|zwei-?wochen\w*|14-?\s*tage\w*|14d\b|n[aä]chsten?\s+(?:zwei\s+)?wochen?\s+(?:planen|train\w*|workouts?)|"
    r"trainingsplan\w*|trainingswoche\w*|workouts?\s+(?:planen|erstellen|schreiben|bauen)|wochenplan\s+training|"
    r"(?:vo2max|schwellen|sweet\s*spot|grundlagen|ga[12]|over[\s-]*under|cadence|torque|intervall\w*)[-\s]*(?:einheit|workout|session))\b"
)
COACH_RX_DNA = re.compile(
    r"(?i)\b(?:rider\s*dna|athlete\s*dna|athleten-?dna|dna\s*(?:profil|analyse|report|scouting)|scouting\s*report|"
    r"wo\s+stehe\s+ich\s+leistungsm[aä][sß]ig|was\s+ist\s+mein\s+limiter|mein\s+limiter|formanalyse|leistungsprofil\s+analys\w*|"
    r"formkurve\w*|leistungsentwicklung|leistungskurve|saisonr[uü]ckblick|power\s*curve)\b"
)
COACH_RX_CHECKIN = re.compile(
    r"(?i)\b(?:rpe\s*\d|beine\s+(?:waren|sind|schwer|wie\s+beton|leer|frisch)|puls\s+war|"
    r"(?:ruhepuls|rhr|hrv|rmssd|kfa|k[oö]rperfett\w*|kreatin\w*)\s*(?:ist|war|liegt|betr[aä]gt|=|:|bei|nehm\w*|ja|nein|\d)|"
    r"(?:kein\s+)?kreatin\b.*\b(?:ja|nein|nehm\w*|supplement\w*)|"
    r"schlecht\s+geschlafen|nur\s+\d+(?:[.,]\d+)?\s*h\s+geschlafen|halsschmerzen|erk[aä]ltet|krank\s+train\w*|"
    r"strava\s+sync\w*|garmin\s+(?:sync\w*|verbinden|connect)|google\s+health\b|pixel\s+watch\b|"
    r"schlaf(?:daten|analyse|phasen|qualit[aä]t|schuld)\b|tiefschlaf\b|rem-?schlaf\b|hauttemperatur\b|atemfrequenz\b|"
    r"hammerhead|karoo\s+(?:sync\w*|verbinden|push)|"
    r"ride\s+check-?in|readiness\s+check|feedback\s+zum\s+(?:ride|training|workout|lauf)|"
    r"training\s+gestern\s+war|einheit\s+gestern|ausfahrt\s+war|"
    r"letzte[rn]?\s+(?:ride|ausfahrt|einheit|lauf)|(?:ride|ausfahrt|einheit|training)\s+am\s+\d{1,2}\.\d{1,2})\b"
)
COACH_RX_DAILY = re.compile(
    r"(?i)\b(?:mein\s+workout|workout\s+heute|workout\s+morgen|was\s+trainier\w+\s+ich|heutiges?\s+(?:workout|training)|"
    r"im\s+training\b|training\s+heute|training\s+morgen|n[aä]chste\s+einheit|"
    r"soll\s+ich\s+(?:heute\s+)?(?:trainieren|fahren|laufen|auf\s+die\s+rolle)|"
    r"auf\s+die\s+rolle|auf\s+der\s+rolle|intervall-?training|\.zwo\b|\.fit\b|karoo\s+workout|ftp\s+test|feld-?test|lsct\b|"
    r"sweet\s*spot\s+workout|tagesform\s+training|readiness\s+heute|7-?s[aä]ulen|"
    r"w/kg|watt/kg|wattzahl\w*|vlamax|laktat\w*|vo2max|durability|fatmax|critical\s*power|w['’]?\s*bal|5s-?peak|hard-?start|30/15\w*)\b|"
    r"\b(?:ftp|cp)\b.*\b(?:watt|w/kg|test|zone|schwelle|entfernt|aktuell|steigern|laktat|peak|rolle|laufen)\b"
)


def is_explicit_coach(prompt):
    return bool(COACH_RX_EXPLICIT.search(str(prompt or "")))


def classify_coach_prompt(prompt):
    """Return `(mode, reason)` when prompt matches a Sport-Coach intent, else `(None, '')`."""
    low = str(prompt or "").strip()
    if not low:
        return None, ""
    explicit = bool(COACH_RX_EXPLICIT.search(low))
    if COACH_RX_MACRO.search(low):
        return "macro", "macro periodization request"
    if COACH_RX_PLAN14.search(low):
        return "plan-14d", "14-day workout planning request"
    if COACH_RX_DNA.search(low):
        return "dna", "Athlete / Rider DNA physiological scouting request"
    if COACH_RX_CHECKIN.search(low):
        return "checkin", "ride feedback / Strava check-in"
    if COACH_RX_DAILY.search(low) or explicit:
        return "daily", ("explicit /atlas-coach" if explicit else "daily workout / adaptation request")
    return None, ""

