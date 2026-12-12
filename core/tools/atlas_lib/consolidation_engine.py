"""Sleep-Time Episodic -> Semantic Consolidation & Bi-Temporal Fact Conflict Scanner.

Stage 1 deterministic computation (0 LLM tokens, Python 3 standard library only, strictly read-only):
  1. `build_consolidation_dossier(brain, days=30)` + `format_consolidation_markdown(dossier)`:
     Reads `brain/journal/<year>/*.md`, groups episodic `Atlas:` log lines per target page,
     identifies hot pages (`>= 3` entries), unconsolidated decisions/preferences, unlinked entries,
     and monthly rollup candidates (`> 45d` daily logs).
  2. `scan_fact_conflicts(brain, limit=50)` + `format_conflicts_scan_markdown(candidates)`:
     Compares typed quantitative & configuration facts across 1-hop graph neighbors (`related:` /
     Markdown links / shared topic folder), strictly respecting `superseded_by:` bi-temporal edges
     and `verified:` timestamps across 4 domains:
       - Windows Power Plans (`Ultimative Leistung` vs `Ausbalanciert` vs `Höchstleistung`)
       - Cycling Thresholds (`FTP` / `CP` in Watts)
       - Labeled Currency Values (`€` / `EUR`)
       - Contract Notice Periods (`X Monate` / `X Wochen`)
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import urllib.parse
from typing import Any

from . import graph_engine

# ---------------------------------------------------------------------------
# 1. Sleep-Time Episodic -> Semantic Consolidation (`atlas.py consolidate`)
# ---------------------------------------------------------------------------

_JOURNAL_DAILY_RX = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")
_JOURNAL_BULLET_RX = re.compile(r"^\s*-\s+(?:(\d{2}:\d{2})\s*·\s*([^·]+?)\s*·\s*)?(.+)$")
_MD_LINK_RX = re.compile(r"\[[^\]]+\]\(([^)#]+)")
_WIKI_LINK_RX = re.compile(r"\[\[([^\]|#]+)")
_BARE_REL_RX = re.compile(
    r"(?<![A-Za-z0-9_/\-.])(?:brain/)?((?:areas|projects|howto|people|self|coach|calendar|skills)/[A-Za-z0-9ÄÖÜäöüß._/\-]+\.md)\b"
)
_NOTHING_NEW_RX = re.compile(r"(?i)^(?:atlas:\s*)?(?:nothing\s+new|nichts\s+neues)\.?$")
_DECISION_RX = re.compile(
    r"(?i)\b(?:entschied\w*|entscheidung\w*|decided|decision|präferenz\w*|prefer\w*|regel\w*|rule\b|"
    r"festgelegt|umgestellt|gewechselt|ab\s+sofort|künftig|standard|parked|geparkt|ersetzt|superseded)\b"
)


def _normalize_journal_target(raw_ref: str) -> str | None:
    s = str(raw_ref or "").strip()
    if not s or s.startswith(("http://", "https://", "mailto:", "#")):
        return None
    if s.startswith("file://"):
        s = urllib.parse.unquote(s)
        m_b = re.search(r"/brain/(.+?\.md)$", s.replace("\\", "/"))
        if not m_b:
            return None
        s = m_b.group(1)
    else:
        s = urllib.parse.unquote(s)
    s = s.replace("\\", "/")
    while s.startswith(("../", "./")):
        s = s[3:] if s.startswith("../") else s[2:]
    if s.startswith("brain/"):
        s = s[6:]
    if s.startswith(("_atlas/", "_secrets/", "journal/")):
        return None
    if not s.endswith(".md"):
        return None
    # Reject bare filename without folder if it's just README.md
    if s == "README.md":
        return None
    return s


def _read_page_verified_date(brain: str, rel: str) -> str:
    p = os.path.join(brain, rel)
    if not os.path.isfile(p):
        return ""
    try:
        with open(p, encoding="utf-8", errors="replace") as fh:
            head = fh.read(3000)
    except OSError:
        return ""
    fm = graph_engine.parse_frontmatter(head)
    v = str(fm.get("verified") or "").strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", v):
        return v
    m_st = re.search(r"(?i)(?:Stand|verified)\s*[:=]?\s*(\d{4}-\d{2}-\d{2})", head)
    return m_st.group(1) if m_st else ""


def build_consolidation_dossier(
    brain: str,
    days: int = 30,
    today: dt.date | None = None,
    rollup_age_days: int = 45,
) -> dict[str, Any]:
    """Deterministically aggregate recent journal entries per entity/page and find monthly rollup candidates."""
    ref_today = today or dt.date.today()
    eff_days = max(1, int(days or 30))
    cutoff = ref_today - dt.timedelta(days=eff_days)
    rollup_cutoff = ref_today - dt.timedelta(days=max(15, int(rollup_age_days or 45)))

    journal_root = os.path.join(brain, "journal")
    daily_files: list[tuple[dt.date, str, str]] = []
    existing_rollups: set[str] = set()

    if os.path.isdir(journal_root):
        for root_d, _dirs, fnames in os.walk(journal_root):
            for fn in sorted(fnames):
                full_p = os.path.join(root_d, fn)
                rel_j = os.path.relpath(full_p, brain).replace("\\", "/")
                m_month = re.match(r"^(\d{4}-\d{2})\.md$", fn)
                if m_month:
                    existing_rollups.add(m_month.group(1))
                    continue
                m_day = _JOURNAL_DAILY_RX.match(fn)
                if not m_day:
                    continue
                try:
                    d_obj = dt.date.fromisoformat(m_day.group(1))
                except ValueError:
                    continue
                daily_files.append((d_obj, rel_j, full_p))

    daily_files.sort(key=lambda x: x[0], reverse=True)

    # Known pages map for resolving bare filenames / wikilinks
    known_by_stem: dict[str, str] = {}
    try:
        idx = graph_engine.sync_index(brain)
        for rel in idx:
            if rel.endswith(".md") and not rel.startswith(("journal/", "_atlas/", "_secrets/")):
                stem = os.path.splitext(os.path.basename(rel))[0].lower()
                if stem not in ("readme", "index"):
                    known_by_stem.setdefault(stem, rel)
    except Exception:
        idx = {}

    entries_total = 0
    substantive_entries = 0
    files_scanned = 0
    pages_activity: dict[str, list[dict[str, Any]]] = {}
    unconsolidated_decisions: list[dict[str, Any]] = []
    unlinked_entries: list[dict[str, Any]] = []
    rollup_buckets: dict[str, list[dict[str, Any]]] = {}

    for d_obj, rel_j, full_p in daily_files:
        d_iso = d_obj.isoformat()
        if d_obj < rollup_cutoff:
            ym = d_iso[:7]
            if ym not in existing_rollups:
                try:
                    sz = os.path.getsize(full_p)
                except OSError:
                    sz = 0
                rollup_buckets.setdefault(ym, []).append({"date": d_iso, "rel": rel_j, "bytes": sz})

        if d_obj < cutoff or d_obj > ref_today:
            continue

        files_scanned += 1
        try:
            with open(full_p, encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
        except OSError:
            continue

        for raw in lines:
            ln = raw.strip()
            if not ln.startswith("- ") and not ln.lower().startswith("atlas:"):
                continue
            if ln.lower().startswith("atlas:"):
                hhmm, scope, body = "", "—", ln.split(":", 1)[1].strip()
            else:
                m_b = _JOURNAL_BULLET_RX.match(ln)
                if not m_b:
                    continue
                hhmm = (m_b.group(1) or "").strip()
                scope = (m_b.group(2) or "—").strip()
                body = (m_b.group(3) or "").strip()
            if not body:
                continue
            entries_total += 1
            if _NOTHING_NEW_RX.match(body):
                continue
            substantive_entries += 1

            # Extract linked target pages (strictly restricted to real in-brain pages)
            targets: list[str] = []
            for m_l in _MD_LINK_RX.finditer(body):
                raw_href = m_l.group(1).strip()
                norm = _normalize_journal_target(raw_href)
                if norm and (norm in idx or os.path.isfile(os.path.join(brain, norm))):
                    if norm not in targets:
                        targets.append(norm)
                elif raw_href.endswith(".md") and not raw_href.startswith(("file://", "http://", "https://", "code/", "/")) and "/" not in raw_href:
                    st_k = os.path.splitext(os.path.basename(urllib.parse.unquote(raw_href)))[0].lower()
                    if st_k in known_by_stem and known_by_stem[st_k] not in targets:
                        targets.append(known_by_stem[st_k])
            for m_w in _WIKI_LINK_RX.finditer(body):
                wk = m_w.group(1).strip().lower()
                if wk in known_by_stem and known_by_stem[wk] not in targets:
                    targets.append(known_by_stem[wk])
            for m_r in _BARE_REL_RX.finditer(body):
                br = m_r.group(1)
                if br not in targets and (br in idx or os.path.isfile(os.path.join(brain, br))):
                    targets.append(br)

            entry = {
                "date": d_iso,
                "time": hhmm,
                "scope": scope,
                "text": body[:220],
                "targets": targets,
            }
            if targets:
                for tgt in targets:
                    pages_activity.setdefault(tgt, []).append(entry)
            else:
                unlinked_entries.append(entry)

            if _DECISION_RX.search(body):
                needs_review = not targets
                stale_targets: list[str] = []
                for tgt in targets:
                    ver = _read_page_verified_date(brain, tgt)
                    if not ver or ver < d_iso:
                        needs_review = True
                        stale_targets.append(f"{tgt} (verified: {ver or 'none'})")
                if needs_review:
                    unconsolidated_decisions.append({
                        "date": d_iso,
                        "scope": scope,
                        "text": body[:220],
                        "targets": targets,
                        "stale_targets": stale_targets,
                    })

    hot_pages: list[dict[str, Any]] = []
    for rel, ents in pages_activity.items():
        if len(ents) >= 3:
            ver = _read_page_verified_date(brain, rel)
            latest_d = max(e["date"] for e in ents)
            hot_pages.append({
                "page": rel,
                "count": len(ents),
                "latest_date": latest_d,
                "verified": ver,
                "stale_vs_journal": bool(not ver or ver < latest_d),
                "samples": [f"{e['date']}: {e['text'][:120]}" for e in ents[:4]],
            })
    hot_pages.sort(key=lambda x: (-x["count"], x["page"]))

    rollup_candidates = [
        {
            "month": ym,
            "count": len(flist),
            "total_bytes": sum(x["bytes"] for x in flist),
            "daily_files": [x["rel"] for x in sorted(flist, key=lambda z: z["date"])],
        }
        for ym, flist in sorted(rollup_buckets.items())
    ]

    return {
        "generated": ref_today.isoformat(),
        "days": eff_days,
        "journal_files_scanned": files_scanned,
        "entries_total": entries_total,
        "substantive_entries": substantive_entries,
        "hot_pages": hot_pages,
        "unconsolidated_decisions": unconsolidated_decisions[:25],
        "unlinked_entries": unlinked_entries[:20],
        "rollup_candidates": rollup_candidates,
        "pages_touched_count": len(pages_activity),
    }


def format_consolidation_markdown(dossier: dict[str, Any]) -> str:
    """Format a Sleep-Time Consolidation dossier into compact Markdown for `atlas-maintainer`."""
    if not isinstance(dossier, dict):
        return ""
    lines = [
        f"# Atlas Sleep-Time Consolidation Dossier ({dossier.get('generated', '')} · last {dossier.get('days', 30)}d)",
        "",
        f"- **Journal files scanned:** {dossier.get('journal_files_scanned', 0)} · "
        f"**Entries:** {dossier.get('substantive_entries', 0)} substantive / {dossier.get('entries_total', 0)} total · "
        f"**Unique pages touched:** {dossier.get('pages_touched_count', 0)}",
    ]

    hot = dossier.get("hot_pages") or []
    lines.append("")
    lines.append(f"## 1. Hot Pages (`>= 3` journal touches: {len(hot)})")
    if hot:
        for hp in hot[:15]:
            stale_tag = " **[STALE vs journal]**" if hp.get("stale_vs_journal") else ""
            lines.append(
                f"- `{hp['page']}` — **{hp['count']} entries** (latest `{hp['latest_date']}`, verified `{hp.get('verified') or '—'}`){stale_tag}"
            )
            for s in (hp.get("samples") or [])[:2]:
                lines.append(f"  - {s}")
    else:
        lines.append("- None (`< 3` entries per page in window).")

    decs = dossier.get("unconsolidated_decisions") or []
    lines.append("")
    lines.append(f"## 2. Unconsolidated Decisions & Preferences ({len(decs)})")
    if decs:
        for dc in decs[:12]:
            tgt_s = ", ".join(f"`{t}`" for t in (dc.get("targets") or [])) or "_unlinked_"
            lines.append(f"- `{dc['date']}` ({tgt_s}): {dc['text']}")
    else:
        lines.append("- All logged decisions appear reflected in up-to-date target pages.")

    unlinked = dossier.get("unlinked_entries") or []
    if unlinked:
        lines.append("")
        lines.append(f"## 3. Unlinked Substantive Entries ({len(unlinked)})")
        for ul in unlinked[:10]:
            lines.append(f"- `{ul['date']}` [{ul.get('scope', '—')}]: {ul['text']}")

    rollups = dossier.get("rollup_candidates") or []
    lines.append("")
    lines.append(f"## 4. Monthly Rollup Candidates (`> 45d` daily logs: {len(rollups)} month(s))")
    if rollups:
        for rc in rollups:
            lines.append(
                f"- **`{rc['month']}`**: {rc['count']} daily log(s) ({rc['total_bytes']:,} bytes) -> candidate for `journal/{rc['month'][:4]}/{rc['month']}.md`"
            )
    else:
        lines.append("- No daily logs older than 45 days pending rollup.")

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# 2. Bi-Temporal Fact Conflict Scanner (`atlas.py conflicts --scan`)
# ---------------------------------------------------------------------------

_SKIP_CONFLICT_PREFIXES = ("_atlas/", "_secrets/", "_archive/", "journal/", "inbox/", "calendar/", "skills/")
_SKIP_CONFLICT_EXACT = {"INDEX.md", "ROUTER.md", "README.md", "tags.md", "settings.md", "MEMORY.md"}
_HISTORIC_STATUSES = {"archived", "superseded", "deprecated", "historic", "obsolete"}

_COMPARATIVE_CUT_RX = re.compile(
    r"(?i)\b(?:als|statt|instead\s+of|rather\s+than|vorher|ehemals|früher|formerly|previously|nicht\s+mehr|vs\.?)\b.*$"
)
_POWER_PLAN_LINE_RX = re.compile(r"(?i)\b(?:energieplan|energiesparplan|power\s*plan|powercfg)\b")
_POWER_PLAN_VAL_RX = re.compile(
    r"(?i)\b(ultimative\s+leistung|ultimate\s+performance|ausbalanciert|balanced|"
    r"h[öo]chstleistung|high\s+performance|energiesparmodus|power\s+saver)\b"
)
_POWER_PLAN_NORM = {
    "ultimative leistung": "Ultimative Leistung",
    "ultimate performance": "Ultimative Leistung",
    "ausbalanciert": "Ausbalanciert",
    "balanced": "Ausbalanciert",
    "höchstleistung": "Höchstleistung",
    "hoechstleistung": "Höchstleistung",
    "high performance": "Höchstleistung",
    "energiesparmodus": "Energiesparmodus",
    "power saver": "Energiesparmodus",
}

_FTP_CP_LINE_RX = re.compile(
    r"(?i)\b(FTP|CP|Critical\s+Power|Functional\s+Threshold(?:\s+Power)?)\b(?:\s*\([^)]*\))?\s*[:=|]?\s*(?:[`*~≈]*\s*)?([1-4]\d{2})\s*W\b"
)
_FTP_TABLE_ROW_RX = re.compile(r"(?i)^\|\s*\*{0,2}(?:FTP(?:\s*\(Cycling\))?|CP(?:\s*&\s*W')?|Critical\s+Power)\*{0,2}\s*\|\s*([^|]+)\|")
_FTP_IGNORE_CTX_RX = re.compile(r"(?i)\b(?:ziel|target|goal|peak|sommer|beispiel|example|archetype|simul|vorher|alt|histor|202[0-4]|zone\s*\d|z[1-6])\b")

_EUR_TABLE_RX = re.compile(r"^\|\s*\*{0,2}([^|*]{3,42}?)\*{0,2}\s*\|\s*([^|]+)\|")
_EUR_BULLET_RX = re.compile(r"^\s*[-*]\s+\*{0,2}([^:*\n]{3,42}?)(?::\*{0,2}|\*{0,2}:)\s*(.+)$")
_EUR_VAL_RX = re.compile(r"(?<![0-9–—-])(\d{1,3}(?:[.,]\d{3})*(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)\s*(?:€|EUR\b)")
_EUR_RANGE_RX = re.compile(r"\d\s*[–—-]\s*\d+\s*(?:€|EUR\b)")
_EUR_GENERIC_LABELS = {
    "betrag", "preis", "kosten", "summe", "gesamt", "total", "wert", "value", "amount",
    "beispiel", "example", "hinweis", "note", "notiz", "budget", "ziel", "target",
    "monat", "jahr", "pro monat", "pro jahr", "differenz", "ersparnis", "rabatt",
}

_NOTICE_CTX_RX = re.compile(r"(?i)\b(?:k[üu]ndigungsfrist|mindestlaufzeit|vertragslaufzeit|notice\s*period)\b")
_NOTICE_VAL_RX = re.compile(r"(?i)\b(\d{1,2})\s*(monat(?:e|en)?|woch(?:e|en)?|tag(?:e|en)?|jahr(?:e|en)?|months?|weeks?|days?)\b")


def _parse_eur_amount(raw_num: str) -> float | None:
    s = raw_num.strip()
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        if len(parts[-1]) == 3 and len(parts[0]) <= 3:
            s = s.replace(",", "")
        else:
            s = s.replace(",", ".")
    elif "." in s:
        parts = s.split(".")
        if len(parts[-1]) == 3 and len(parts[0]) <= 3:
            s = s.replace(".", "")
    try:
        val = float(s)
        return round(val, 2) if 0.5 <= val <= 1_000_000.0 else None
    except ValueError:
        return None


def _norm_label(label: str) -> str:
    s = re.sub(r"[`*_~()\[\]]", "", str(label or "")).strip().lower()
    s = re.sub(r"\s+", " ", s)
    return s


def _norm_notice_unit(unit: str, count: int = 2) -> str:
    u = unit.lower()
    if u.startswith(("monat", "month")):
        return "Monat" if count == 1 else "Monate"
    if u.startswith(("woch", "week")):
        return "Woche" if count == 1 else "Wochen"
    if u.startswith(("tag", "day")):
        return "Tag" if count == 1 else "Tage"
    if u.startswith(("jahr", "year")):
        return "Jahr" if count == 1 else "Jahre"
    return u


def _extract_page_facts(rel: str, text: str, fm: dict[str, Any]) -> dict[str, Any]:
    """Extract typed facts + bi-temporal `verified` date from one non-superseded Markdown page."""
    verified = str(fm.get("verified") or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", verified):
        m_st = re.search(r"(?i)(?:Stand|verified)\s*[:=]?\s*(\d{4}-\d{2}-\d{2})", text[:3000])
        verified = m_st.group(1) if m_st else ""

    # Strip frontmatter and fenced code blocks so code/examples don't pollute fact extraction
    body = text
    fm_end = graph_engine.frontmatter_end_offset(text)
    if fm_end > 0:
        body = text[fm_end:]
    body_clean = re.sub(r"```.*?```", "", body, flags=re.S)

    power_plans: list[tuple[str, str]] = []
    ftp_vals: list[tuple[str, int, str]] = []
    currency_facts: dict[str, tuple[float, str]] = {}
    notice_facts: dict[str, tuple[str, str]] = {}

    cur_heading = os.path.splitext(os.path.basename(rel))[0].replace("-", " ").lower()
    for raw_ln in body_clean.splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if ln.startswith("#"):
            cur_heading = _norm_label(ln.lstrip("# "))
            continue
        if ln.startswith("<!--"):
            continue

        # 1. Windows Power Plan
        if _POWER_PLAN_LINE_RX.search(ln):
            active_part = _COMPARATIVE_CUT_RX.sub("", ln)
            m_pp = _POWER_PLAN_VAL_RX.search(active_part)
            if m_pp:
                key_pp = re.sub(r"\s+", " ", m_pp.group(1).strip().lower())
                norm_pp = _POWER_PLAN_NORM.get(key_pp, m_pp.group(1).strip())
                power_plans.append((norm_pp, ln[:150]))

        # 2. Cycling Threshold (FTP / CP Watts)
        if not _FTP_IGNORE_CTX_RX.search(ln):
            active_part = _COMPARATIVE_CUT_RX.sub("", ln)
            m_ft_row = _FTP_TABLE_ROW_RX.match(active_part)
            if m_ft_row:
                m_w = re.search(r"([1-4]\d{2})\s*W\b", m_ft_row.group(1), re.I)
                if m_w:
                    lbl_t = "CP" if "cp" in ln.split("|")[1].lower() and "ftp" not in ln.split("|")[1].lower() else "FTP"
                    ftp_vals.append((lbl_t, int(m_w.group(1)), ln[:150]))
            else:
                m_fc = _FTP_CP_LINE_RX.search(active_part)
                if m_fc:
                    lbl_t = "CP" if m_fc.group(1).lower() in ("cp", "critical power") else "FTP"
                    ftp_vals.append((lbl_t, int(m_fc.group(2)), ln[:150]))

        # 3. Labeled Currency Values (`€` / `EUR`)
        if ("€" in ln or "EUR" in ln) and not _EUR_RANGE_RX.search(ln):
            active_part = _COMPARATIVE_CUT_RX.sub("", ln)
            m_row = _EUR_TABLE_RX.match(active_part)
            m_bul = _EUR_BULLET_RX.match(active_part) if not m_row else None
            if m_row:
                lbl_c = _norm_label(m_row.group(1))
                val_zone = m_row.group(2)
            elif m_bul:
                lbl_c = _norm_label(m_bul.group(1))
                val_zone = m_bul.group(2)
            else:
                lbl_c, val_zone = "", ""
            if lbl_c and len(lbl_c) >= 4 and lbl_c not in _EUR_GENERIC_LABELS and not lbl_c.isdigit():
                eur_matches = _EUR_VAL_RX.findall(val_zone)
                if len(eur_matches) == 1:
                    amt = _parse_eur_amount(eur_matches[0])
                    if amt is not None and lbl_c not in currency_facts:
                        currency_facts[lbl_c] = (amt, ln[:150])

        # 4. Contract Notice Periods (`Kündigungsfrist` / `Mindestlaufzeit`)
        if _NOTICE_CTX_RX.search(ln):
            active_part = _COMPARATIVE_CUT_RX.sub("", ln)
            m_nv = _NOTICE_VAL_RX.search(active_part)
            if m_nv:
                cnt_nv = int(m_nv.group(1))
                val_str = f"{cnt_nv} {_norm_notice_unit(m_nv.group(2), cnt_nv)}"
                ctx_k = cur_heading[:40] or "contract"
                notice_facts.setdefault(ctx_k, (val_str, ln[:150]))

    # Extract outgoing links for 1-hop neighbor graph
    out_links: set[str] = set()
    for rel_item in graph_engine.as_list(fm.get("related")):
        norm_r = _normalize_journal_target(str(rel_item))
        if norm_r:
            out_links.add(norm_r)
        elif str(rel_item).strip().endswith(".md"):
            # Resolve relative to page directory
            joined = os.path.normpath(os.path.join(os.path.dirname(rel), str(rel_item).strip())).replace("\\", "/")
            if not joined.startswith(".."):
                out_links.add(joined)
    for m_l in _MD_LINK_RX.finditer(body_clean):
        raw_t = urllib.parse.unquote(m_l.group(1).strip())
        if raw_t.startswith(("http://", "https://", "mailto:", "#")):
            continue
        if raw_t.startswith("file://"):
            norm_f = _normalize_journal_target(raw_t)
            if norm_f:
                out_links.add(norm_f)
            continue
        if raw_t.endswith(".md"):
            joined = os.path.normpath(os.path.join(os.path.dirname(rel), raw_t)).replace("\\", "/")
            if not joined.startswith(".."):
                out_links.add(joined)

    return {
        "rel": rel,
        "verified": verified,
        "folder": os.path.dirname(rel),
        "power_plans": power_plans,
        "ftp_vals": ftp_vals,
        "currency": currency_facts,
        "notice": notice_facts,
        "out_links": out_links,
    }


def _cluster_connected(pairs: list[tuple[str, str]]) -> list[list[str]]:
    """Group pairwise conflicting pages into connected components so multi-page conflicts appear once."""
    adj: dict[str, set[str]] = {}
    for a, b in pairs:
        adj.setdefault(a, set()).add(b)
        adj.setdefault(b, set()).add(a)
    seen: set[str] = set()
    comps: list[list[str]] = []
    for node in sorted(adj.keys()):
        if node in seen:
            continue
        stack = [node]
        comp: list[str] = []
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            comp.append(cur)
            for nb in adj.get(cur, ()):
                if nb not in seen:
                    stack.append(nb)
        comps.append(sorted(comp))
    return comps


def scan_fact_conflicts(brain: str, limit: int = 50) -> list[dict[str, Any]]:
    """Scan non-superseded 1-hop knowledge neighbors for diverging typed facts (Power Plan, FTP/CP, EUR, Notice Period)."""
    eff_limit = max(1, min(200, int(limit or 50)))
    pages: dict[str, dict[str, Any]] = {}

    for root_d, dirs, fnames in os.walk(brain):
        rel_dir = os.path.relpath(root_d, brain).replace("\\", "/")
        if rel_dir == ".":
            rel_dir = ""
        # Prune protected/non-knowledge directories early
        dirs[:] = [
            d for d in sorted(dirs)
            if not d.startswith((".", "_"))
            and not any(
                ((f"{rel_dir}/{d}" if rel_dir else d) + "/").startswith(pref)
                for pref in _SKIP_CONFLICT_PREFIXES
            )
        ]
        for fn in sorted(fnames):
            if not fn.endswith(".md"):
                continue
            rel = f"{rel_dir}/{fn}" if rel_dir else fn
            if rel in _SKIP_CONFLICT_EXACT or any(rel.startswith(p) for p in _SKIP_CONFLICT_PREFIXES):
                continue
            full_p = os.path.join(root_d, fn)
            try:
                with open(full_p, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            fm = graph_engine.parse_frontmatter(text)
            # Strictly respect `superseded_by:` and historicized statuses!
            sup = fm.get("superseded_by")
            if sup and str(sup).strip() not in ("", "[]", "none", "null"):
                continue
            status_s = str(fm.get("status") or "").strip().lower()
            if status_s in _HISTORIC_STATUSES:
                continue
            pages[rel] = _extract_page_facts(rel, text, fm)

    if len(pages) < 2:
        return []

    # Build undirected 1-hop neighbor map (explicit links + same topic folder for high-signal siblings)
    neighbors: dict[str, set[str]] = {r: set() for r in pages}
    by_folder: dict[str, list[str]] = {}
    for rel, info in pages.items():
        if info["folder"]:
            by_folder.setdefault(info["folder"], []).append(rel)
        for dst in info["out_links"]:
            if dst in pages and dst != rel:
                neighbors[rel].add(dst)
                neighbors[dst].add(rel)

    # Also pull 1-hop SQLite edges if graph DB exists (fast, read-only)
    try:
        conn = graph_engine.open_graph_db(brain)
        try:
            for src, dst in conn.execute("SELECT src, dst FROM edges"):
                if src in pages and dst in pages and src != dst:
                    neighbors[src].add(dst)
                    neighbors[dst].add(src)
        finally:
            conn.close()
    except Exception:
        pass

    # Same-folder siblings in canonical topic folders (areas/<group>/, coach/) are 1-hop neighbors
    for folder, flist in by_folder.items():
        if folder.startswith(("areas/", "coach")) and len(flist) <= 25:
            for i in range(len(flist)):
                for j in range(i + 1, len(flist)):
                    neighbors[flist[i]].add(flist[j])
                    neighbors[flist[j]].add(flist[i])

    candidates: list[dict[str, Any]] = []

    def _mk_id(metric_type: str, ctx_key: str, rels: list[str]) -> str:
        raw_k = f"{metric_type}:{ctx_key}:{','.join(sorted(rels))}"
        return "cf-" + hashlib.sha1(raw_k.encode("utf-8")).hexdigest()[:8]

    # 1. Windows Power Plan conflicts
    pp_pairs: list[tuple[str, str]] = []
    pp_primary: dict[str, tuple[str, str]] = {}
    for rel, info in pages.items():
        if info["power_plans"]:
            pp_primary[rel] = info["power_plans"][0]
    for rel_a, (val_a, _) in pp_primary.items():
        for rel_b in neighbors.get(rel_a, ()):
            if rel_b > rel_a and rel_b in pp_primary:
                if pp_primary[rel_b][0] != val_a:
                    pp_pairs.append((rel_a, rel_b))
    for comp in _cluster_connected(pp_pairs):
        vals = sorted(
            [
                {"page": r, "value": pp_primary[r][0], "verified": pages[r]["verified"], "snippet": pp_primary[r][1]}
                for r in comp
            ],
            key=lambda x: (x["verified"] or "0000-00-00", x["page"]),
            reverse=True,
        )
        uniq_v = sorted({v["value"] for v in vals})
        candidates.append({
            "id": _mk_id("power_plan", "windows_power_plan", comp),
            "entity_pages": comp,
            "metric_type": "power_plan",
            "context_key": "Windows Energieplan",
            "values": vals,
            "summary": f"Windows Energieplan mismatch across {len(comp)} linked pages: {' vs. '.join(uniq_v)}",
            "severity": "high",
        })

    # 2. Cycling Threshold (FTP / CP) conflicts (>= 5 W delta across neighbors)
    for thresh_kind in ("FTP", "CP"):
        th_primary: dict[str, tuple[int, str]] = {}
        for rel, info in pages.items():
            matched = [x for x in info["ftp_vals"] if x[0] == thresh_kind]
            if matched:
                th_primary[rel] = (matched[0][1], matched[0][2])
        th_pairs: list[tuple[str, str]] = []
        for rel_a, (wa, _) in th_primary.items():
            for rel_b in neighbors.get(rel_a, ()):
                if rel_b > rel_a and rel_b in th_primary:
                    if abs(wa - th_primary[rel_b][0]) >= 5:
                        th_pairs.append((rel_a, rel_b))
        for comp in _cluster_connected(th_pairs):
            vals = sorted(
                [
                    {"page": r, "value": f"{th_primary[r][0]} W", "verified": pages[r]["verified"], "snippet": th_primary[r][1]}
                    for r in comp
                ],
                key=lambda x: (x["verified"] or "0000-00-00", x["page"]),
                reverse=True,
            )
            uniq_v = sorted({v["value"] for v in vals})
            candidates.append({
                "id": _mk_id("cycling_threshold", thresh_kind, comp),
                "entity_pages": comp,
                "metric_type": "cycling_threshold",
                "context_key": thresh_kind,
                "values": vals,
                "summary": f"{thresh_kind} mismatch across {len(comp)} linked pages: {' vs. '.join(uniq_v)}",
                "severity": "medium",
            })

    # 3. Labeled Currency (`€` / `EUR`) conflicts on identical context label across 1-hop neighbors
    cur_pairs_by_lbl: dict[str, list[tuple[str, str]]] = {}
    for rel_a, info_a in pages.items():
        if not info_a["currency"]:
            continue
        for rel_b in neighbors.get(rel_a, ()):
            if rel_b <= rel_a:
                continue
            info_b = pages[rel_b]
            for lbl, (amt_a, _) in info_a["currency"].items():
                if lbl in info_b["currency"]:
                    amt_b = info_b["currency"][lbl][0]
                    if abs(amt_a - amt_b) >= 1.0:
                        cur_pairs_by_lbl.setdefault(lbl, []).append((rel_a, rel_b))
    for lbl, pairs in sorted(cur_pairs_by_lbl.items()):
        for comp in _cluster_connected(pairs):
            vals = sorted(
                [
                    {
                        "page": r,
                        "value": f"{pages[r]['currency'][lbl][0]:g} €",
                        "verified": pages[r]["verified"],
                        "snippet": pages[r]["currency"][lbl][1],
                    }
                    for r in comp
                    if lbl in pages[r]["currency"]
                ],
                key=lambda x: (x["verified"] or "0000-00-00", x["page"]),
                reverse=True,
            )
            uniq_v = sorted({v["value"] for v in vals})
            candidates.append({
                "id": _mk_id("currency", lbl, comp),
                "entity_pages": comp,
                "metric_type": "currency",
                "context_key": lbl,
                "values": vals,
                "summary": f"Amount mismatch for '{lbl}' across {len(comp)} linked pages: {' vs. '.join(uniq_v)}",
                "severity": "medium",
            })

    # 4. Contract Notice Period conflicts across 1-hop neighbors
    not_pairs_by_ctx: dict[str, list[tuple[str, str]]] = {}
    for rel_a, info_a in pages.items():
        if not info_a["notice"]:
            continue
        for rel_b in neighbors.get(rel_a, ()):
            if rel_b <= rel_a:
                continue
            info_b = pages[rel_b]
            for ctx_k, (nv_a, _) in info_a["notice"].items():
                # Match same context heading OR when both pages have a single notice period
                other_k = ctx_k if ctx_k in info_b["notice"] else (next(iter(info_b["notice"])) if len(info_a["notice"]) == 1 and len(info_b["notice"]) == 1 else None)
                if other_k and info_b["notice"][other_k][0] != nv_a:
                    not_pairs_by_ctx.setdefault(ctx_k, []).append((rel_a, rel_b))
    for ctx_k, pairs in sorted(not_pairs_by_ctx.items()):
        for comp in _cluster_connected(pairs):
            vals = []
            for r in comp:
                n_map = pages[r]["notice"]
                v_pair = n_map.get(ctx_k) or (next(iter(n_map.values())) if n_map else None)
                if v_pair:
                    vals.append({"page": r, "value": v_pair[0], "verified": pages[r]["verified"], "snippet": v_pair[1]})
            vals.sort(key=lambda x: (x["verified"] or "0000-00-00", x["page"]), reverse=True)
            uniq_v = sorted({v["value"] for v in vals})
            if len(uniq_v) >= 2:
                candidates.append({
                    "id": _mk_id("notice_period", ctx_k, comp),
                    "entity_pages": comp,
                    "metric_type": "notice_period",
                    "context_key": ctx_k,
                    "values": vals,
                    "summary": f"Notice period mismatch across {len(comp)} linked pages: {' vs. '.join(uniq_v)}",
                    "severity": "medium",
                })

    sev_rank = {"high": 0, "medium": 1, "low": 2}
    candidates.sort(key=lambda c: (sev_rank.get(c["severity"], 9), c["metric_type"], c["id"]))
    return candidates[:eff_limit]


def format_conflicts_scan_markdown(candidates: list[dict[str, Any]]) -> str:
    """Format Bi-Temporal Fact Conflict Scanner results into a clear Markdown review report."""
    if not candidates:
        return "No cross-page fact conflicts detected across active 1-hop neighbors.\n"
    lines = [f"# Bi-Temporal Fact Conflict Scan ({len(candidates)} candidate(s))", ""]
    for c in candidates:
        lines.append(f"## `{c['id']}` · [{str(c.get('severity', 'medium')).upper()}] {c['summary']}")
        vals = c.get("values") or []
        dates = [v["verified"] for v in vals if v.get("verified")]
        newest = max(dates) if dates else ""
        for v in vals:
            vd = v.get("verified") or "unverified"
            age_tag = ""
            if newest and v.get("verified"):
                age_tag = " *(NEWER)*" if v["verified"] == newest and len(set(dates)) > 1 else (" *(OLDER)*" if v["verified"] < newest else "")
            lines.append(f"- `{v['page']}` (`verified: {vd}`{age_tag}): **{v['value']}**")
            if v.get("snippet"):
                lines.append(f"  > {v['snippet']}")
        lines.append("")
    return "\n".join(lines)
