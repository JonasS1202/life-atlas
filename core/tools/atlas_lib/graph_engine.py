"""Atlas Knowledge-Graph & Dual-Tokenizer SQLite FTS5 Engine (Python 3 stdlib only).

Maintains the derived cache `<BRAIN>/_atlas/cache/index.sqlite` (incremental sync by `(mtime, size)` with optional
time budget and automatic self-healing if the database is missing, corrupt, or from an older schema version).
"""
import datetime as dt
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.parse

from atlas_lib.frontmatter import (
    frontmatter_end_offset,
    normalize_frontmatter_tags,
    parse_frontmatter,
    strip_yaml_comment,
    unquote_yaml_scalar as _unquote_yaml_scalar,
)

SCHEMA_VERSION = "2"
MAX_PARSE_BYTES = 262_144  # 256 KB per Markdown note is generous while bounding worst-case I/O
SKIP_DIRS = {".git", "_secrets", "_archive", "_atlas", "node_modules", "__pycache__", ".obsidian", ".trash"}
TEXT_EXTS = {".md", ".txt"}

EDGE_WEIGHTS = {
    "related": 1.5,
    "body": 1.0,
    "journal": 0.5,
    "tree": 0.0,
}

LINK_RX = re.compile(r"(?<!!)\[([^\]\r\n]*)\]\(([^)\s]+)\)")
WIKILINK_RX = re.compile(r"(?<!!)\[\[([^\[\]\r\n]+?)\]\]")
TICK_RX = re.compile(
    r"`((?:brain/)?[A-Za-z0-9_.-]+/[^`\s]+\.md)`"
)
BRAIN_PATH_RX = re.compile(
    r"(?<![:/\w])(`?)((?:brain/)?[A-Za-z0-9_.-]+/"
    r"[^\s`()\[\]<>\"',;:]+?\.md)\1"
)
HEADING_RX = re.compile(r"(?m)^(#{1,6})[ \t]+([^\r\n]+?)[ \t]*#*[ \t]*$")
_H1_RX = re.compile(r"(?m)^#[ \t]+([^\r\n]+?)[ \t]*#*[ \t]*$")
LOCAL_EXT_RX = re.compile(
    r"(?i)\.(?:pdf|png|jpe?g|webp|gif|svg|txt|md|csv|tsv|json|ya?ml|xml|ics|eml|msg|docx?|xlsx?|pptx?|zip|html?)$"
)

# Generic nouns and structural labels never auto-linked as single standalone words in `atlas.py link`
LINK_STOPWORDS = {
    "readme", "overview", "index", "router", "bank", "konto", "girokonto", "home", "work", "arbeit",
    "sport", "coach", "health", "gesundheit", "finanzen", "finance", "steuern", "steuer", "versicherung",
    "vertrag", "contract", "contracts", "person", "people", "project", "projekt", "projects", "projekte",
    "area", "areas", "bereich", "notizen", "notes", "profil", "profile", "kalender", "calendar", "inbox",
    "journal", "settings", "test", "tests", "atlas", "haus", "wohnung", "auto", "strom", "internet",
    "handy", "telefon", "mail", "email", "schule", "studium", "reise", "urlaub", "training", "laufen",
    "rennrad", "allgemein", "general", "sonstiges", "misc", "todo", "todos", "aufgaben", "ideas", "ideen",
    "files", "archive", "archiv", "template", "vorlage", "kontoauszug", "depot", "sparplan",
}

PROMPT_STOPWORDS = {
    # German function words, pronouns, auxiliaries & common conversational / meta-chat words
    "aber", "ach", "aktuell", "alle", "allem", "allen", "aller", "alles", "also", "andere", "anderen", "anderer",
    "anderes", "anfang", "angeschaut", "anschauen", "antwort", "antworten", "auch", "auf", "aufgefallen",
    "aus", "ausgefuehrt", "ausgeführt", "besser", "benutzt", "benutzen", "bei", "beim", "bin", "bis", "bitte",
    "bzw", "chat", "chats", "da", "dabei", "dadurch", "dafuer", "dafür", "daher", "damit", "ach", "danke", "dann",
    "daran", "darauf", "daraus", "darin", "darum", "darunter", "das", "dass", "davon", "dazu", "dein", "deine",
    "deinem", "deinen", "deiner", "dem", "den", "denke", "denken", "denn", "der", "des", "dessen", "dich", "die",
    "dies", "diese", "diesem", "diesen", "dieser", "dieses", "dinge", "dir", "doch", "dort", "du", "durch",
    "eben", "eigentlich", "ein", "eine", "einem", "einen", "einer", "eines", "einfach", "einige", "einmal", "er",
    "erklaer", "erkläre", "erklaere", "erklär", "erklaeren", "erklären", "erst", "es", "etwa", "etwas", "euch",
    "euer", "eure", "falls", "fast", "fehlt", "fehlen", "fehlgeschlagen", "fertig", "finde", "finden", "folgende",
    "frage", "fragen", "fuer", "für", "ganz", "ganze", "gar", "gebaut", "geaendert", "geändert", "gefragt",
    "gegen", "gehen", "geht", "geladen", "geloescht", "gelöscht", "gemacht", "genau", "geoeffnet", "geöffnet",
    "gerade", "gern", "gerne", "gesagt", "geschickt", "geschrieben", "gesehen", "gesendet", "gewollt", "gezeigt",
    "gib", "gibt", "ging", "gleich", "gleiche", "gleichen", "gleicher", "gleiches", "gut", "gute", "hochgeladen",
    "angepasst", "erstellt",
    "hab", "habe", "haben", "hallo", "hat", "hatte", "hatten", "heisst", "heißt", "heute", "hier", "hin",
    "hinter", "ich", "ihm", "ihn", "ihnen", "ihr", "ihre", "ihrem", "ihren", "ihrer", "immer", "in", "indem",
    "info", "infos", "ins", "irgendwann", "irgendwas", "irgendwie", "irgendwo", "ist", "ja", "jede", "jedem",
    "jeden", "jeder", "jedes", "jetzt", "kann", "kannst", "kein", "keine", "keinem", "keinen", "keiner", "klar",
    "koennen", "können", "könnte", "koennte", "komisch", "komische", "komischen", "korrigieren", "kurz", "kurze",
    "laeuft", "läuft", "lange", "laenger", "länger", "lass", "lassen", "letzte", "letzten", "liegt", "los",
    "mach", "mache", "machen", "macht", "mal", "man", "mehr", "mein", "meine", "meinem", "meinen", "meiner",
    "meines", "mich", "mir", "mit", "moechte", "möchte", "moin", "morgen", "muss", "müssen", "muessen", "nach",
    "nachricht", "nachrichten", "neben", "nein", "neue", "neuen", "neuer", "neues", "nicht", "nichts", "noch",
    "nochmal", "nun", "nur", "ob", "oben", "oder", "oeffnen", "öffnen", "oft", "ohne", "ok", "okay", "passt",
    "pfad", "ploetzlich", "plötzlich", "problem", "prompt", "prompts", "pruefen", "prüfen", "punkt", "punkte",
    "recht", "richtig", "sag", "sage", "sagen", "schau", "schauen", "schon", "screenshot", "screenshots", "sehe",
    "sehen", "sehr", "sei", "sein", "seine", "seinem", "seinen", "seiner", "seit", "seite", "seiten", "selbst",
    "sich", "sie", "siehst", "sieht", "sind", "so", "sofort", "soll", "sollte", "sondern", "sonst", "sowie",
    "steh", "steht", "stimmt", "teil", "text", "thema", "thinking", "tiefer", "trotzdem", "tun", "ueber", "über",
    "ueberhaupt", "überhaupt", "um", "und", "uns", "unser", "unsere", "unten", "unter", "update", "updates",
    "viel", "viele", "vielleicht", "vom", "von", "vor", "vorher", "wann", "war", "waren", "warum", "was", "weg",
    "weil", "weiter", "weitere", "welche", "welchem", "welchen", "welcher", "welches", "wenig", "wenn", "wer",
    "werde", "werden", "wichtig", "wie", "wieder", "wieso", "will", "wir", "wird", "wirklich", "wo", "woher",
    "wohin", "wohl", "wollen", "woran", "wurde", "wurden", "zeig", "zeige", "zeigen", "zeit", "zu", "zuerst",
    "zum", "zur", "zusammen", "zwar", "zwischen", "atlas",
    # English function words & common conversational / meta-chat words
    "about", "actually", "after", "again", "all", "already", "also", "always", "and", "answer", "any", "are",
    "ask", "asked", "been", "before", "being", "better", "between", "both", "but", "can", "chat", "check",
    "could", "did", "does", "doing", "done", "each", "else", "even", "every", "explain", "find", "first", "fix",
    "for", "from", "get", "give", "going", "good", "had", "has", "have", "having", "hello", "here", "her", "hers",
    "him", "his", "how", "into", "its", "just", "keep", "know", "let", "like", "look", "looks", "made", "make",
    "many", "may", "mean", "message", "more", "most", "much", "must", "need", "never", "new", "next", "not",
    "now", "off", "only", "other", "our", "out", "over", "own", "path", "please", "prompt", "put", "question",
    "really", "right", "same", "say", "screen", "see", "seem", "seems", "should", "show", "some", "something",
    "still", "strange", "such", "suddenly", "sure", "take", "tell", "than", "that", "the", "their", "them",
    "then", "there", "these", "they", "thing", "things", "think", "this", "those", "through", "time", "too",
    "under", "until", "update", "use", "used", "using", "very", "want", "was", "way", "weird", "well", "were",
    "what", "when", "where", "which", "while", "who", "whom", "why", "will", "with", "within", "without",
    "work", "works", "would", "wrong", "you", "your", "yours",
}


# ---------------------------------------------------------------- helpers & normalization

def fwd(p):
    return os.path.normpath(p).replace("\\", "/")


def norm_text(s):
    s = str(s or "").lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    return s.replace("\\", "/")


def expand_umlaut_tokens(text):
    """Return space-joined ae/oe/ue/ss variants ONLY for words containing German umlauts/eszett."""
    extras = []
    seen = set()
    for w in re.findall(r"[\w-]+", text or ""):
        low = w.lower()
        if any(ch in low for ch in ("ä", "ö", "ü", "ß")):
            folded = norm_text(low)
            if folded != low and folded not in seen:
                seen.add(folded)
                extras.append(folded)
    return " ".join(extras)


def as_list(v):
    return [v] if isinstance(v, str) and v else (list(v) if isinstance(v, list) else [])


def as_str(v):
    return v.strip() if isinstance(v, str) else ""


def slugify_heading(title):
    """GitHub/Markdown-compatible section anchor slug."""
    s = str(title or "").strip()
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"[`*_~]", "", s)
    s = s.lower().strip()
    s = re.sub(r"[^\w\s-]", "", s, flags=re.UNICODE)
    s = re.sub(r"[\s]+", "-", s).strip("-")
    s = re.sub(r"-{2,}", "-", s)
    return s


_SYSTEM_REL_PREFIXES = ("_", ".", "journal/", "inbox/", "skills/", "calendar/")
_ROOT_STRUCTURAL_FILES = {"INDEX.md", "ROUTER.md", "README.md", "tags.md", "settings.md", "glossary.md"}


def is_user_knowledge_rel(rel):
    """True for any user knowledge page in `brain/` (standard or custom top-level folders, flat or nested)."""
    if not rel or rel in _ROOT_STRUCTURAL_FILES:
        return False
    return not rel.startswith(_SYSTEM_REL_PREFIXES)


def is_folder_hub(rel):
    """True for structural index/hub files (INDEX.md, ROUTER.md, folder READMEs except project/self pages)."""
    if rel in ("INDEX.md", "ROUTER.md", "README.md", "tags.md", "settings.md"):
        return True
    if rel.endswith("/README.md"):
        parts = rel.split("/")
        # `projects/<slug>/README.md` is a real project entity; `self/README.md` is the user's profile page
        if parts[0] == "projects" and len(parts) == 3:
            return False
        if rel == "self/README.md":
            return False
        return True
    return False


def is_daily_log_file(rel):
    return bool(re.match(r"^journal/\d{4}/\d{4}-\d{2}-\d{2}\.md$", rel))


# ---------------------------------------------------------------- offset-preserving masking

def _blank_keep_nl(s):
    return re.sub(r"[^\r\n]", " ", s)


def mask_fenced_and_fm(text):
    """Blank YAML frontmatter and fenced code blocks (``` or ~~~) while preserving exact string length & newlines."""
    if not text:
        return ""
    fm_end = frontmatter_end_offset(text)
    out = []
    if fm_end:
        out.append(_blank_keep_nl(text[:fm_end]))
    pos = fm_end
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in text[pos:].splitlines(keepends=True):
        if not in_fence:
            m = re.match(r"^[ \t]{0,3}(`{3,}|~{3,})", line)
            if m:
                in_fence = True
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
                out.append(_blank_keep_nl(line))
            else:
                out.append(line)
        else:
            out.append(_blank_keep_nl(line))
            m_close = re.match(rf"^[ \t]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*\r?\n?$", line)
            if m_close:
                in_fence = False
    return "".join(out)


def _mask_inline_code_line(line):
    """Linear-time CommonMark single-line backtick span masker (`O(L)`, zero regex backtracking)."""
    if "`" not in line:
        return line
    n = len(line)
    chars = list(line)
    i = 0
    while i < n:
        if chars[i] != "`":
            i += 1
            continue
        j = i
        while j < n and chars[j] == "`":
            j += 1
        run_len = j - i
        k = j
        closed_end = -1
        while k < n:
            if chars[k] != "`":
                if chars[k] in ("\r", "\n"):
                    break
                k += 1
                continue
            m_end = k
            while m_end < n and chars[m_end] == "`":
                m_end += 1
            if (m_end - k) == run_len:
                closed_end = m_end
                break
            k = m_end
        if closed_end > 0:
            for p in range(i, closed_end):
                if chars[p] not in ("\r", "\n"):
                    chars[p] = " "
            i = closed_end
        else:
            i = j
    return "".join(chars)


def mask_all_code(text):
    """Blank YAML frontmatter, fenced code blocks, and inline code spans (`...`), preserving exact string offsets."""
    masked = mask_fenced_and_fm(text)
    if "`" not in masked:
        return masked
    return "".join(_mask_inline_code_line(ln) for ln in masked.splitlines(keepends=True))


_PROSE_MASK_PATTERNS = (
    re.compile(r"(?m)^#{1,6}[ \t]+[^\r\n]*$"),
    re.compile(r"!?\[[^\]\r\n]*\]\([^)\r\n]*\)"),
    re.compile(r"!?\[[^\]\r\n]*\]\[[^\]\r\n]*\]"),
    re.compile(r"!?\[\[[^\[\]\r\n]+\]\]"),
    re.compile(r"(?:(?:https?|file)://|mailto:)[^\s<>)\]]+"),
    re.compile(r"<[^>\r\n]+>"),
)


def mask_prose_for_mentions(text, mask_inline_code=True):
    """Blank frontmatter, code, headings, existing links/wikilinks, URLs, HTML tags, and table separator lines."""
    masked = mask_all_code(text) if mask_inline_code else mask_fenced_and_fm(text)
    for rx in _PROSE_MASK_PATTERNS:
        masked = rx.sub(lambda m: _blank_keep_nl(m.group(0)), masked)
    out_lines = []
    for ln in masked.splitlines(keepends=True):
        if "|" in ln and "-" in ln:
            s = ln.strip()
            if s and all(c in "|-: \t" for c in s):
                out_lines.append(_blank_keep_nl(ln))
                continue
        out_lines.append(ln)
    return "".join(out_lines)


# ---------------------------------------------------------------- parsing & link resolution

def extract_headings(text, masked_code=None):
    """Return `[(anchor, title, line_no)]` outside frontmatter and code blocks."""
    mc = masked_code if masked_code is not None else mask_all_code(text)
    out = []
    seen = set()
    for m in HEADING_RX.finditer(mc):
        # Read actual title from original text at identical span so inline code inside headings isn't lost
        raw_line = text[m.start():m.end()]
        hm = HEADING_RX.match(raw_line)
        title = hm.group(2).strip() if hm else m.group(2).strip()
        base_anchor = slugify_heading(title)
        if not base_anchor:
            continue
        anchor = base_anchor
        idx = 1
        while anchor in seen:
            anchor = f"{base_anchor}-{idx}"
            idx += 1
        seen.add(anchor)
        line_no = mc[:m.start()].count("\n") + 1
        out.append((anchor, title, line_no))
    return out


def clean_entity_title(title, rel=""):
    t = re.sub(r"[`*_]", "", str(title or "")).strip()
    t = re.sub(r"(?i)^(?:project|projekt|person|area|bereich)\s*:\s*", "", t).strip()
    if rel.startswith("journal/") and "·" in t:
        return ""
    return t


def _line_context(text, pos, max_len=140):
    line_start = text.rfind("\n", 0, pos) + 1
    line_end = text.find("\n", pos)
    if line_end < 0:
        line_end = len(text)
    s = text[line_start:line_end].strip()
    s = re.sub(r"\s+", " ", s)
    return s[:max_len]


def _parse_page_file(full_path, rel):
    try:
        with open(full_path, encoding="utf-8", errors="replace") as fh:
            text = fh.read() if rel == "glossary.md" else fh.read(MAX_PARSE_BYTES)
    except OSError:
        return None
    fm = parse_frontmatter(text)
    masked_code = mask_all_code(text)
    masked_fenced = mask_fenced_and_fm(text)

    headings = extract_headings(text, masked_code)
    m_h1 = _H1_RX.search(masked_code)
    if m_h1:
        raw_h1 = text[m_h1.start():m_h1.end()]
        hm1 = _H1_RX.match(raw_h1)
        title = re.sub(r"[`*_]", "", hm1.group(1) if hm1 else m_h1.group(1)).strip()
    else:
        title = ""

    summary = as_str(fm.get("summary"))[:160]
    tags = [t.lower().strip() for t in as_list(fm.get("tags")) if str(t).strip()]
    aliases = [a.strip() for a in as_list(fm.get("aliases")) if len(str(a).strip()) >= 2]
    due = [str(d).strip() for d in as_list(fm.get("due")) if str(d).strip()]
    paths = [
        str(p).strip()
        for p in (as_list(fm.get("paths")) or as_list(fm.get("path")))
        if str(p).strip() and "<" not in str(p)
    ]
    status = as_str(fm.get("status"))
    verified = as_str(fm.get("verified"))
    valid_until = as_str(fm.get("valid_until"))
    sources = [str(s).strip() for s in as_list(fm.get("sources")) if str(s).strip()]
    related = [str(r).strip() for r in as_list(fm.get("related")) if str(r).strip()]

    glossary = []
    if rel == "glossary.md":
        for line in text.splitlines():
            cell = line.split("|")[1] if line.startswith("|") and line.count("|") >= 3 else line
            glossary += [t.strip() for t in re.findall(r"\*\*([^*]{3,60})\*\*", cell)]

    # Raw link candidates for edge resolution once all page metadata is available
    raw_links = []
    for m in LINK_RX.finditer(masked_code):
        orig = LINK_RX.match(text[m.start():m.end()])
        href = (orig.group(2) if orig else m.group(2)).strip()
        if not href or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", href) or href.startswith(("~", "/")) or "<" in href:
            continue
        raw_links.append(("md", href, _line_context(text, m.start())))

    for m in WIKILINK_RX.finditer(masked_code):
        inner = text[m.start() + 2:m.end() - 2].strip()
        if inner and "<" not in inner:
            raw_links.append(("wiki", inner, _line_context(text, m.start())))

    for m in TICK_RX.finditer(masked_fenced):
        t_rel = m.group(1)
        if t_rel.startswith("brain/"):
            t_rel = t_rel[6:]
        raw_links.append(("tick", t_rel, _line_context(text, m.start())))

    # Clean FTS body (frontmatter stripped, markdown links unwrapped to labels, umlaut shadow tokens appended)
    fm_end = frontmatter_end_offset(text)
    body_raw = text[fm_end:]
    body_clean = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", body_raw)
    umlaut_extra = expand_umlaut_tokens(f"{title} {' '.join(aliases)} {summary} {body_clean}")
    norm_body = body_clean + ("\n" + umlaut_extra if umlaut_extra else "")

    entry = {
        "title": title,
        "summary": summary,
        "tags": tags,
        "aliases": [a for a in aliases if len(a) >= 3],
        "_all_aliases": aliases,
        "due": due,
        "paths": paths,
        "status": status,
        "verified": verified,
        "valid_until": valid_until,
        "sources": sources,
        "related": related,
    }
    if rel == "glossary.md":
        entry["glossary"] = glossary

    return {
        "entry": entry,
        "headings": headings,
        "raw_links": raw_links,
        "norm_body": norm_body,
    }


def _build_lookup_maps(known_rels, entries):
    """Build fast lookup maps for resolving paths, stems, titles, and aliases to canonical `rel`."""
    rel_lower = {r.lower(): r for r in known_rels}
    by_stem = {}
    by_name = {}
    for r in known_rels:
        base = os.path.basename(r)
        stem = os.path.splitext(base)[0].lower()
        if stem != "readme":
            by_stem.setdefault(stem, []).append(r)
        elif r.startswith("projects/") and r.count("/") == 2:
            proj_slug = r.split("/")[1].lower()
            by_stem.setdefault(proj_slug, []).append(r)
    for r, e in entries.items():
        if r.startswith("_"):
            continue
        ct = clean_entity_title(e.get("title", ""), r)
        if ct:
            by_name.setdefault(ct.lower(), []).append(r)
        raw_t = (e.get("title") or "").strip()
        if raw_t and raw_t.lower() != ct.lower():
            by_name.setdefault(raw_t.lower(), []).append(r)
        for a in (e.get("_all_aliases") or e.get("aliases") or []):
            al = a.strip().lower()
            if al:
                by_name.setdefault(al, []).append(r)
    # Deduplicate lists while preserving deterministic sorted order
    for d in (by_stem, by_name):
        for k, v in list(d.items()):
            d[k] = sorted(set(v))
    return rel_lower, by_stem, by_name


def _resolve_target_internal(raw_ref, src_rel, known_rels, rel_lower, by_stem, by_name):
    """Resolve a page reference (`path`, `../path`, `[[Target#Sec|Label]]`) -> `(dst_rel_or_None, section_str, cands)`."""
    ref = str(raw_ref or "").strip()
    if "|" in ref:
        ref = ref.split("|", 1)[0].strip()
    if "#" in ref:
        page_part, sec_part = ref.split("#", 1)
    else:
        page_part, sec_part = ref, ""
    page_part = page_part.strip()
    sec_part = sec_part.strip()
    if page_part.startswith("brain/"):
        page_part = page_part[6:]

    if not page_part:
        return (src_rel if sec_part and src_rel in known_rels else None), sec_part, ([src_rel] if src_rel else [])

    # 1. Relative to src_rel directory
    page_part = urllib.parse.unquote(page_part) if "%" in page_part else page_part
    if src_rel:
        cand_rel = fwd(os.path.normpath(os.path.join(os.path.dirname(src_rel), page_part)))
        for c in (cand_rel, cand_rel + ".md", fwd(os.path.join(cand_rel, "README.md"))):
            if c in known_rels:
                return c, sec_part, [c]
            if c.lower() in rel_lower:
                hit = rel_lower[c.lower()]
                return hit, sec_part, [hit]

    # 2. Direct brain-relative path
    norm_p = fwd(page_part)
    for c in (norm_p, norm_p + ".md", fwd(os.path.join(norm_p, "README.md"))):
        if c in known_rels:
            return c, sec_part, [c]
        if c.lower() in rel_lower:
            hit = rel_lower[c.lower()]
            return hit, sec_part, [hit]

    # 3. Stem match (`max-muster` -> `people/max-muster.md`)
    low = page_part.lower()
    if low.endswith(".md"):
        low = low[:-3]
    stems = by_stem.get(low, [])
    if len(stems) == 1:
        return stems[0], sec_part, stems
    if len(stems) > 1:
        return None, sec_part, stems

    # 4. Title / Alias match
    names = by_name.get(page_part.lower(), [])
    if len(names) == 1:
        return names[0], sec_part, names
    if len(names) > 1:
        return None, sec_part, names

    # Folded umlaut fallback on title/alias/stem
    folded = norm_text(page_part)
    folded_hits = set()
    for k, v in by_stem.items():
        if norm_text(k) == folded:
            folded_hits.update(v)
    for k, v in by_name.items():
        if norm_text(k) == folded:
            folded_hits.update(v)
    cands = sorted(folded_hits)
    if len(cands) == 1:
        return cands[0], sec_part, cands
    return None, sec_part, cands


def _classify_edge_kind(src_rel, dst_rel, source_type):
    if source_type == "related":
        return "related"
    if src_rel.startswith("journal/"):
        return "journal"
    if is_folder_hub(src_rel) or is_folder_hub(dst_rel):
        return "tree"
    return "body"


def _resolve_edges_for_page(src_rel, entry, raw_links, known_rels, rel_lower, by_stem, by_name):
    """Return list of `(src, dst, kind, anchor, context)` tuples for one page."""
    edges_map = {}

    for rel_ref in entry.get("related", []):
        dst, sec, _cands = _resolve_target_internal(rel_ref, src_rel, known_rels, rel_lower, by_stem, by_name)
        if dst and dst != src_rel:
            anchor = slugify_heading(sec) if sec else ""
            edges_map[(src_rel, dst, "related", anchor)] = f"related: {rel_ref}"[:160]

    for ltype, raw_target, ctx in raw_links:
        if ltype == "md":
            if "#" in raw_target:
                p_part, s_part = raw_target.split("#", 1)
            else:
                p_part, s_part = raw_target, ""
            if not p_part:
                continue
            p_dec = urllib.parse.unquote(p_part) if "%" in p_part else p_part
            cand = fwd(os.path.normpath(os.path.join(os.path.dirname(src_rel), p_dec)))
            dst = None
            if cand in known_rels:
                dst = cand
            elif cand.lower() in rel_lower:
                dst = rel_lower[cand.lower()]
            elif fwd(os.path.join(cand, "README.md")) in known_rels:
                dst = fwd(os.path.join(cand, "README.md"))
            if dst and dst != src_rel:
                kind = _classify_edge_kind(src_rel, dst, "body")
                anchor = slugify_heading(s_part) if s_part else ""
                edges_map.setdefault((src_rel, dst, kind, anchor), ctx[:160])
        elif ltype == "wiki":
            dst, sec, _cands = _resolve_target_internal(raw_target, src_rel, known_rels, rel_lower, by_stem, by_name)
            if dst and dst != src_rel:
                kind = _classify_edge_kind(src_rel, dst, "body")
                anchor = slugify_heading(sec) if sec else ""
                edges_map.setdefault((src_rel, dst, kind, anchor), ctx[:160])
        elif ltype == "tick":
            dst = raw_target if raw_target in known_rels else rel_lower.get(raw_target.lower())
            if dst and dst != src_rel:
                kind = _classify_edge_kind(src_rel, dst, "body")
                edges_map.setdefault((src_rel, dst, kind, ""), ctx[:160])

    return [(s, d, k, a, c) for (s, d, k, a), c in edges_map.items()]


# ---------------------------------------------------------------- SQLite connection & sync

def default_db_path(brain):
    return os.path.join(brain, "_atlas", "cache", "index.sqlite")


def _remove_db_files(db_path):
    for suffix in ("", "-wal", "-shm", "-journal"):
        p = db_path + suffix
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


def _init_schema(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            val TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS pages (
            rel         TEXT PRIMARY KEY,
            title       TEXT NOT NULL,
            summary     TEXT NOT NULL,
            tags        TEXT NOT NULL,
            aliases     TEXT NOT NULL,
            due         TEXT NOT NULL,
            paths       TEXT NOT NULL,
            status      TEXT NOT NULL,
            verified    TEXT NOT NULL,
            valid_until TEXT NOT NULL,
            sources     TEXT NOT NULL,
            related     TEXT NOT NULL,
            glossary    TEXT NOT NULL,
            mtime       REAL NOT NULL,
            size        INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS headings (
            rel         TEXT NOT NULL,
            anchor      TEXT NOT NULL,
            title       TEXT NOT NULL,
            line_no     INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (rel, anchor)
        );
        CREATE TABLE IF NOT EXISTS edges (
            src         TEXT NOT NULL,
            dst         TEXT NOT NULL,
            kind        TEXT NOT NULL,
            anchor      TEXT NOT NULL,
            context     TEXT NOT NULL,
            PRIMARY KEY (src, dst, kind, anchor)
        );
        CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst);
        CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(src);
        CREATE TABLE IF NOT EXISTS raw_links (
            src         TEXT NOT NULL,
            ltype       TEXT NOT NULL,
            target      TEXT NOT NULL,
            context     TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_raw_links_src ON raw_links(src);
        CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
            rel UNINDEXED,
            title,
            aliases,
            tags,
            summary,
            norm_body,
            tokenize='unicode61 remove_diacritics 2',
            prefix='2 3'
        );
        """
    )
    has_trigram = False
    try:
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS pages_trigram USING fts5(
                rel UNINDEXED,
                title,
                aliases,
                norm_body,
                tokenize='trigram'
            );
            """
        )
        has_trigram = True
    except sqlite3.OperationalError:
        has_trigram = False
    conn.execute("INSERT OR REPLACE INTO meta(key, val) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
    conn.execute("INSERT OR REPLACE INTO meta(key, val) VALUES ('has_trigram', ?)", ("1" if has_trigram else "0",))
    conn.execute("INSERT OR REPLACE INTO meta(key, val) VALUES ('edges_dirty', '0')")


def _is_sqlite_lock_error(exc):
    msg = str(exc or "").lower()
    return isinstance(exc, sqlite3.OperationalError) and ("locked" in msg or "busy" in msg)


def _is_sqlite_corrupt_error(exc):
    if _is_sqlite_lock_error(exc):
        return False
    msg = str(exc or "").lower()
    return isinstance(exc, sqlite3.DatabaseError) and any(
        tok in msg
        for tok in (
            "malformed",
            "not a database",
            "corrupt",
            "disk image",
            "file is encrypted",
            "no such table",
            "no such column",
        )
    )


def open_graph_db(brain, db_path=None):
    """Open `index.sqlite`, recreating it ONLY on genuine corruption/schema mismatch — never on lock contention."""
    path = db_path or default_db_path(brain)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    recreated = False
    for attempt in range(4):
        conn = None
        try:
            conn = sqlite3.connect(path, timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.DatabaseError as wal_exc:
                if not _is_sqlite_lock_error(wal_exc):
                    raise
            conn.execute("PRAGMA synchronous=NORMAL")
            row = conn.execute(
                "SELECT val FROM meta WHERE key='schema_version'"
            ).fetchone() if conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='meta'"
            ).fetchone() else None
            if row is None:
                with conn:
                    _init_schema(conn)
            elif row["val"] != SCHEMA_VERSION:
                conn.close()
                _remove_db_files(path)
                recreated = True
                continue
            else:
                # Lightweight sanity check on pages & pages_fts
                conn.execute("SELECT count(*) FROM pages").fetchone()
                conn.execute("SELECT count(*) FROM pages_fts").fetchone()
            return conn
        except sqlite3.DatabaseError as exc:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            if _is_sqlite_lock_error(exc):
                if attempt < 3:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise
            if not recreated and _is_sqlite_corrupt_error(exc):
                _remove_db_files(path)
                recreated = True
                continue
            raise
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _init_schema(conn)
    return conn


def _priority(rel):
    if rel.startswith("projects/") or rel in ("glossary.md", "tags.md", "settings.md"):
        return 0
    return 1 if rel.startswith(("people/", "self/", "calendar/", "coach/")) else 2


def _row_to_entry(row):
    entry = {
        "title": row["title"],
        "summary": row["summary"],
        "tags": json.loads(row["tags"] or "[]"),
        "aliases": json.loads(row["aliases"] or "[]"),
        "due": json.loads(row["due"] or "[]"),
        "paths": json.loads(row["paths"] or "[]"),
        "status": row["status"],
        "verified": row["verified"],
        "valid_until": row["valid_until"],
        "sources": json.loads(row["sources"] or "[]"),
        "related": json.loads(row["related"] or "[]"),
        "sig": [round(float(row["mtime"]), 6), int(row["size"])],
    }
    if row["rel"] == "glossary.md":
        entry["glossary"] = json.loads(row["glossary"] or "[]")
    return entry


def sync_index(brain, budget=None, db_path=None):
    """Incrementally sync `brain/` into `_atlas/cache/index.sqlite` and return `{rel: entry}` dict."""
    start = time.monotonic()
    path = db_path or default_db_path(brain)

    disk = {}
    if os.path.isdir(brain):
        for dp, dns, fns in os.walk(brain):
            dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and not d.startswith("."))
            for fn in fns:
                if os.path.splitext(fn)[1].lower() not in TEXT_EXTS:
                    continue
                full = os.path.join(dp, fn)
                rel = os.path.relpath(full, brain).replace("\\", "/")
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                disk[rel] = (full, round(st.st_mtime, 6), st.st_size)

    recreated = False
    for attempt in range(4):
        conn = None
        try:
            conn = open_graph_db(brain, path)
            trigram_row = conn.execute("SELECT val FROM meta WHERE key='has_trigram'").fetchone()
            has_trigram = bool(trigram_row and trigram_row["val"] == "1")

            cached_rows = conn.execute("SELECT * FROM pages").fetchall()
            cached = {r["rel"]: r for r in cached_rows}

            files = {}
            todo = []
            for rel, (full, mtime, size) in disk.items():
                row = cached.get(rel)
                if row is not None and abs(float(row["mtime"]) - mtime) < 1e-5 and int(row["size"]) == size:
                    files[rel] = _row_to_entry(row)
                else:
                    todo.append((_priority(rel), rel, full, mtime, size))

            removed = [r for r in cached if r not in disk]
            parsed_batch = []
            budget_exceeded = False
            for _prio, rel, full, mtime, size in sorted(todo):
                if budget is not None and (time.monotonic() - start) > budget:
                    budget_exceeded = True
                    # Keep stale entry in returned dict until next call finishes budget
                    if rel in cached:
                        files[rel] = _row_to_entry(cached[rel])
                    continue
                parsed = _parse_page_file(full, rel)
                if parsed is not None:
                    entry = parsed["entry"]
                    entry["sig"] = [mtime, size]
                    files[rel] = entry
                    parsed_batch.append((rel, mtime, size, parsed))

            dirty_row = conn.execute("SELECT val FROM meta WHERE key='edges_dirty'").fetchone()
            prev_dirty = bool(dirty_row and dirty_row["val"] == "1")
            identity_changed = bool(removed)
            if not identity_changed:
                for rel, _mt, _sz, parsed in parsed_batch:
                    old_r = cached.get(rel)
                    if old_r is None:
                        identity_changed = True
                        break
                    e = parsed["entry"]
                    if old_r["title"] != e["title"] or json.loads(old_r["aliases"] or "[]") != e["aliases"]:
                        identity_changed = True
                        break

            if budget_exceeded and not (removed or parsed_batch):
                with conn:
                    conn.execute("INSERT OR REPLACE INTO meta(key, val) VALUES ('edges_dirty', '1')")
            elif removed or parsed_batch or (prev_dirty and not budget_exceeded):
                known_md = {r for r in disk if r.lower().endswith(".md")}
                rel_lower, by_stem, by_name = _build_lookup_maps(known_md, files)
                parsed_rels = {rel for rel, _mt, _sz, _p in parsed_batch}
                with conn:
                    for r in removed:
                        conn.execute("DELETE FROM pages WHERE rel = ?", (r,))
                        conn.execute("DELETE FROM headings WHERE rel = ?", (r,))
                        conn.execute("DELETE FROM edges WHERE src = ? OR dst = ?", (r, r))
                        conn.execute("DELETE FROM raw_links WHERE src = ?", (r,))
                        conn.execute("DELETE FROM pages_fts WHERE rel = ?", (r,))
                        if has_trigram:
                            conn.execute("DELETE FROM pages_trigram WHERE rel = ?", (r,))

                    for rel, mtime, size, parsed in parsed_batch:
                        e = parsed["entry"]
                        conn.execute("DELETE FROM headings WHERE rel = ?", (rel,))
                        conn.execute("DELETE FROM edges WHERE src = ?", (rel,))
                        conn.execute("DELETE FROM raw_links WHERE src = ?", (rel,))
                        conn.execute("DELETE FROM pages_fts WHERE rel = ?", (rel,))
                        if has_trigram:
                            conn.execute("DELETE FROM pages_trigram WHERE rel = ?", (rel,))

                        conn.execute(
                            """
                            INSERT OR REPLACE INTO pages(
                                rel, title, summary, tags, aliases, due, paths, status,
                                verified, valid_until, sources, related, glossary, mtime, size
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                rel,
                                e["title"],
                                e["summary"],
                                json.dumps(e["tags"], ensure_ascii=False),
                                json.dumps(e["aliases"], ensure_ascii=False),
                                json.dumps(e["due"], ensure_ascii=False),
                                json.dumps(e["paths"], ensure_ascii=False),
                                e["status"],
                                e["verified"],
                                e["valid_until"],
                                json.dumps(e["sources"], ensure_ascii=False),
                                json.dumps(e["related"], ensure_ascii=False),
                                json.dumps(e.get("glossary", []), ensure_ascii=False),
                                mtime,
                                size,
                            ),
                        )
                        if parsed["headings"]:
                            conn.executemany(
                                "INSERT OR IGNORE INTO headings(rel, anchor, title, line_no) VALUES (?, ?, ?, ?)",
                                [(rel, anc, htitle, lno) for anc, htitle, lno in parsed["headings"]],
                            )
                        if parsed["raw_links"]:
                            conn.executemany(
                                "INSERT INTO raw_links(src, ltype, target, context) VALUES (?, ?, ?, ?)",
                                [(rel, lt, tgt, ctx) for lt, tgt, ctx in parsed["raw_links"]],
                            )
                        edges = _resolve_edges_for_page(
                            rel, e, parsed["raw_links"], known_md, rel_lower, by_stem, by_name
                        )
                        if edges:
                            conn.executemany(
                                "INSERT OR REPLACE INTO edges(src, dst, kind, anchor, context) VALUES (?, ?, ?, ?, ?)",
                                edges,
                            )

                        # Do not index structural boilerplate in FTS search if excluded
                        if not rel.startswith("_") and rel not in ("tags.md", "settings.md", "ROUTER.md"):
                            aliases_txt = " ".join(e.get("_all_aliases") or e["aliases"])
                            tags_txt = " ".join(e["tags"])
                            conn.execute(
                                "INSERT INTO pages_fts(rel, title, aliases, tags, summary, norm_body) VALUES (?, ?, ?, ?, ?, ?)",
                                (rel, e["title"], aliases_txt, tags_txt, e["summary"], parsed["norm_body"]),
                            )
                            if has_trigram:
                                conn.execute(
                                    "INSERT INTO pages_trigram(rel, title, aliases, norm_body) VALUES (?, ?, ?, ?)",
                                    (rel, e["title"], aliases_txt, parsed["norm_body"]),
                                )

                    if budget_exceeded and (identity_changed or parsed_batch or removed or prev_dirty):
                        conn.execute("INSERT OR REPLACE INTO meta(key, val) VALUES ('edges_dirty', '1')")
                    elif identity_changed or prev_dirty:
                        # SQLite-only incoming-edge healing (< 5 ms, 0 disk reads): re-resolve cached raw_links + related
                        # for untouched pages whenever target identities changed or a prior budget cut deferred healing.
                        raw_by_src = {}
                        for rl_row in conn.execute("SELECT src, ltype, target, context FROM raw_links"):
                            s_rel = rl_row["src"]
                            if s_rel not in parsed_rels and s_rel in files:
                                raw_by_src.setdefault(s_rel, []).append(
                                    (rl_row["ltype"], rl_row["target"], rl_row["context"])
                                )
                        heal_srcs = set(raw_by_src.keys()) | {
                            r for r, e in files.items() if r not in parsed_rels and e.get("related")
                        }
                        for s_rel in heal_srcs:
                            conn.execute("DELETE FROM edges WHERE src = ?", (s_rel,))
                            h_edges = _resolve_edges_for_page(
                                s_rel, files[s_rel], raw_by_src.get(s_rel, []),
                                known_md, rel_lower, by_stem, by_name,
                            )
                            if h_edges:
                                conn.executemany(
                                    "INSERT OR REPLACE INTO edges(src, dst, kind, anchor, context) VALUES (?, ?, ?, ?, ?)",
                                    h_edges,
                                )
                        conn.execute("INSERT OR REPLACE INTO meta(key, val) VALUES ('edges_dirty', '0')")
            # Strip internal helper key before returning
            for e in files.values():
                e.pop("_all_aliases", None)
            conn.close()
            return files
        except sqlite3.DatabaseError as exc:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            if _is_sqlite_lock_error(exc):
                if attempt < 3:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                break
            if not recreated and _is_sqlite_corrupt_error(exc):
                _remove_db_files(path)
                recreated = True
                continue
            break

    # Ultimate fail-open fallback (in-memory dict without crashing)
    fallback = {}
    for rel, (full, mtime, size) in disk.items():
        parsed = _parse_page_file(full, rel)
        if parsed is not None:
            e = parsed["entry"]
            e.pop("_all_aliases", None)
            e["sig"] = [mtime, size]
            fallback[rel] = e
    return fallback


# ---------------------------------------------------------------- FTS5 & Trigram Search + 1-Hop Specificity

def _fts_token_query(term, prefix=True):
    """Build a safe FTS5 MATCH expression for a single term (handling punctuation, short tokens, and prefixes)."""
    tokens = re.findall(r"[\w]+", str(term or ""), flags=re.UNICODE)
    if not tokens:
        return ""
    parts = []
    for tok in tokens:
        safe = tok.replace('"', "")
        if not safe:
            continue
        if prefix and len(safe) >= 2:
            parts.append(f'"{safe}"*')
        else:
            parts.append(f'"{safe}"')
    return " AND ".join(parts)


def query_term_matches(conn, term, has_trigram=True, exact_word=False):
    """Return `{rel: bm25_boost}` for a single term using `pages_fts` first and `pages_trigram` fallback."""
    out = {}
    raw = str(term or "").strip()
    if not raw:
        return out
    variants = [raw]
    folded = norm_text(raw)
    if folded and folded != raw.lower():
        variants.append(folded)

    for v in variants:
        q = _fts_token_query(v, prefix=not exact_word)
        if not q:
            continue
        try:
            rows = conn.execute(
                "SELECT rel, bm25(pages_fts, 0.0, 10.0, 6.0, 8.0, 5.0, 1.0) AS rank FROM pages_fts WHERE pages_fts MATCH ? LIMIT 60",
                (q,),
            ).fetchall()
            for r in rows:
                # sqlite3 bm25() returns negative numbers (more negative = better match)
                score = max(0.25, min(15.0, -float(r["rank"])))
                if score > out.get(r["rel"], 0.0):
                    out[r["rel"]] = score
        except sqlite3.DatabaseError:
            pass

    # Trigram fallback for >= 3 char compound substrings (e.g. "rückgewinnung" in "Kundenrückgewinnung")
    clean_len = len(re.sub(r"\s+", "", raw))
    if len(out) < 3 and clean_len >= 3:
        if has_trigram:
            for v in variants:
                tri_q = '"' + v.replace('"', '""') + '"'
                try:
                    rows = conn.execute(
                        "SELECT rel, bm25(pages_trigram, 0.0, 8.0, 5.0, 1.0) AS rank FROM pages_trigram WHERE pages_trigram MATCH ? LIMIT 40",
                        (tri_q,),
                    ).fetchall()
                    for r in rows:
                        score = max(0.2, min(8.0, -float(r["rank"]) * 0.6))
                        if score > out.get(r["rel"], 0.0):
                            out[r["rel"]] = score
                except sqlite3.DatabaseError:
                    pass
        else:
            like_pat = f"%{folded}%"
            try:
                rows = conn.execute(
                    "SELECT rel FROM pages_fts WHERE lower(norm_body) LIKE ? OR lower(title) LIKE ? LIMIT 40",
                    (like_pat, like_pat),
                ).fetchall()
                for r in rows:
                    out.setdefault(r["rel"], 1.0)
            except sqlite3.DatabaseError:
                pass
    return out


def expand_1hop_neighbors(brain, seed_rels, skip_pages=None, max_neighbors=3, include_daily_logs=False, db_path=None):
    """Specificity-weighted 1-hop graph expansion (`score = w_kind / ln(1 + deg_total(dst))`).

    Suppresses `INDEX.md`, `ROUTER.md`, folder `README.md` hubs (`tree` edges = 0.0), and already-hit pages.
    Returns `[(neighbor_rel, score, via_rel, kind)]`.
    """
    seeds = [r for r in (seed_rels or []) if r]
    if not seeds or max_neighbors <= 0:
        return []
    skip = set(skip_pages or ()) | set(seeds) | {"INDEX.md", "ROUTER.md", "tags.md", "settings.md"}

    conn = open_graph_db(brain, db_path)
    try:
        placeholders = ",".join("?" for _ in seeds)
        edge_rows = conn.execute(
            f"""
            SELECT src, dst, kind FROM edges
            WHERE kind != 'tree' AND (src IN ({placeholders}) OR dst IN ({placeholders}))
            """,
            tuple(seeds) + tuple(seeds),
        ).fetchall()
        if not edge_rows:
            return []

        cands = {}  # neighbor -> list of (seed, kind)
        seed_set = set(seeds)
        for r in edge_rows:
            s, d, k = r["src"], r["dst"], r["kind"]
            w = EDGE_WEIGHTS.get(k, 0.0)
            if w <= 0.0:
                continue
            if s in seed_set and d not in skip and not d.startswith("_") and not is_folder_hub(d):
                if include_daily_logs or not is_daily_log_file(d):
                    cands.setdefault(d, []).append((s, k))
            if d in seed_set and s not in skip and not s.startswith("_") and not is_folder_hub(s):
                if include_daily_logs or not is_daily_log_file(s):
                    cands.setdefault(s, []).append((d, k))

        if not cands:
            return []

        cand_list = list(cands.keys())
        c_ph = ",".join("?" for _ in cand_list)
        # Compute total non-tree degree (in + out) for each candidate node
        deg_map = {c: 0 for c in cand_list}
        for row in conn.execute(
            f"SELECT src AS node, count(*) AS cnt FROM edges WHERE kind != 'tree' AND src IN ({c_ph}) GROUP BY src",
            tuple(cand_list),
        ):
            deg_map[row["node"]] = deg_map.get(row["node"], 0) + int(row["cnt"])
        for row in conn.execute(
            f"SELECT dst AS node, count(*) AS cnt FROM edges WHERE kind != 'tree' AND dst IN ({c_ph}) GROUP BY dst",
            tuple(cand_list),
        ):
            deg_map[row["node"]] = deg_map.get(row["node"], 0) + int(row["cnt"])

        scored = []
        for cand, links in cands.items():
            deg = max(1, deg_map.get(cand, 1))
            denom = math.log(1.0 + deg)
            # Deduplicate (seed, cand) keeping highest-weight edge kind per seed
            by_seed = {}
            for seed, k in links:
                w = EDGE_WEIGHTS.get(k, 0.0)
                if seed not in by_seed or w > by_seed[seed][0]:
                    by_seed[seed] = (w, k)
            total_score = sum(w / denom for w, _k in by_seed.values())
            best_seed, (_bw, best_kind) = max(by_seed.items(), key=lambda kv: kv[1][0])
            scored.append((cand, round(total_score, 4), best_seed, best_kind))

        scored.sort(key=lambda x: (-x[1], x[0]))
        return scored[:max_neighbors]
    finally:
        conn.close()


def _tokenize_search_terms(terms):
    """Split multi-word queries and compounds into atomic search tokens while preserving phrase candidates."""
    if isinstance(terms, str):
        terms = [terms]
    raw_inputs = [str(w).strip() for w in (terms or []) if str(w).strip()]
    if not raw_inputs:
        return [], []
    phrases = []
    for item in raw_inputs:
        if " " in item and len(item) >= 4:
            phrases.append(item)
    if len(raw_inputs) >= 2 and all(" " not in x for x in raw_inputs):
        joined = " ".join(raw_inputs)
        if len(joined) >= 4:
            phrases.append(joined)

    split_all = []
    for item in raw_inputs:
        for tok in re.split(r"\s+", item):
            cl = tok.strip(".,;:!?()[]\"'`«»„“”")
            if cl:
                split_all.append(cl)

    multi = len(split_all) > 1
    words = []
    seen = set()

    def _push(tok):
        kl = tok.lower()
        if kl and kl not in seen:
            seen.add(kl)
            words.append(tok)

    for i, tok in enumerate(split_all):
        low_t = tok.lower()
        norm_t = norm_text(low_t)
        # Preserve model/grade bigrams like "Model Y", "Gr 56", "Pro X"
        if i + 1 < len(split_all):
            nxt = split_all[i + 1]
            if len(nxt) <= 3 and re.match(r"^[A-Za-z0-9]+$", nxt) and low_t not in PROMPT_STOPWORDS and norm_t not in PROMPT_STOPWORDS:
                phrases.append(f"{tok} {nxt}")
        if multi and (low_t in PROMPT_STOPWORDS or norm_t in PROMPT_STOPWORDS or len(tok) < 2):
            continue
        _push(tok)
        # Decompose hyphenated/slashed compounds (e.g. "Kfz-Versicherung" -> "Kfz", "Versicherung")
        if "-" in tok or "/" in tok:
            for sub in re.split(r"[-/]+", tok):
                sub_l = sub.lower()
                if len(sub) >= 3 and sub.isalpha() and sub_l not in PROMPT_STOPWORDS and norm_text(sub_l) not in PROMPT_STOPWORDS:
                    _push(sub)

    if not words:
        for tok in split_all:
            _push(tok)
    dedup_phrases = []
    seen_p = set()
    for p in phrases:
        pl = p.lower()
        if pl not in seen_p:
            seen_p.add(pl)
            dedup_phrases.append(p)
    return words, dedup_phrases


def _query_split_signals(conn, term, has_trigram=True, exact_word=False):
    """Return `(fts_scores, trigram_scores)` separately for Reciprocal Rank Fusion (RRF)."""
    fts_out, tri_out = {}, {}
    raw = str(term or "").strip()
    if not raw:
        return fts_out, tri_out
    variants = [raw]
    folded = norm_text(raw)
    if folded and folded != raw.lower():
        variants.append(folded)

    for v in variants:
        q = _fts_token_query(v, prefix=not exact_word)
        if not q:
            continue
        try:
            rows = conn.execute(
                "SELECT rel, bm25(pages_fts, 0.0, 10.0, 6.0, 8.0, 5.0, 1.0) AS rank FROM pages_fts WHERE pages_fts MATCH ? LIMIT 60",
                (q,),
            ).fetchall()
            for r in rows:
                score = max(0.25, min(15.0, -float(r["rank"])))
                if score > fts_out.get(r["rel"], 0.0):
                    fts_out[r["rel"]] = score
        except sqlite3.DatabaseError:
            pass

    clean_len = len(re.sub(r"\s+", "", raw))
    if clean_len >= 3:
        if has_trigram:
            for v in variants:
                tri_q = '"' + v.replace('"', '""') + '"'
                try:
                    rows = conn.execute(
                        "SELECT rel, bm25(pages_trigram, 0.0, 8.0, 5.0, 1.0) AS rank FROM pages_trigram WHERE pages_trigram MATCH ? LIMIT 50",
                        (tri_q,),
                    ).fetchall()
                    for r in rows:
                        score = max(0.2, min(10.0, -float(r["rank"]) * 0.6))
                        if score > tri_out.get(r["rel"], 0.0):
                            tri_out[r["rel"]] = score
                except sqlite3.DatabaseError:
                    pass
        elif len(fts_out) < 3:
            like_pat = f"%{folded}%"
            try:
                rows = conn.execute(
                    "SELECT rel FROM pages_fts WHERE lower(norm_body) LIKE ? OR lower(title) LIKE ? LIMIT 40",
                    (like_pat, like_pat),
                ).fetchall()
                for r in rows:
                    tri_out.setdefault(r["rel"], 1.0)
            except sqlite3.DatabaseError:
                pass
    return fts_out, tri_out


def _temporal_recency_score(rel, entry, today_d, now_ts):
    """Gentle recency factor protecting canonical knowledge pages from stale journal noise."""
    age_days = None
    ver = str((entry or {}).get("verified") or "").strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", ver):
        try:
            age_days = max(0.0, float((today_d - dt.date.fromisoformat(ver)).days))
        except ValueError:
            age_days = None
    if age_days is None and rel.startswith("journal/"):
        m_jd = re.search(r"(\d{4}-\d{2}-\d{2})\.md$", rel)
        if m_jd:
            try:
                age_days = max(0.0, float((today_d - dt.date.fromisoformat(m_jd.group(1))).days))
            except ValueError:
                age_days = None
    if age_days is None:
        sig = (entry or {}).get("sig") or []
        if sig and isinstance(sig[0], (int, float)) and sig[0] > 0:
            age_days = max(0.0, (now_ts - float(sig[0])) / 86400.0)
    if age_days is None:
        age_days = 180.0
    if rel.startswith("journal/"):
        return 0.68 * math.exp(-age_days / 60.0)
    return 0.75 + 0.25 * math.exp(-age_days / 730.0)


def _to_ranks(score_map):
    ordered = sorted(score_map.items(), key=lambda kv: (-kv[1], kv[0]))
    return {rel: idx_r + 1 for idx_r, (rel, _sc) in enumerate(ordered)}


def _decompose_compound_subterms(raw_w, canon, idx):
    """Pure-stdlib German/compound fallback: split an unmatched >=10-char word using the brain's own tags, titles & aliases."""
    if not raw_w or not re.fullmatch(r"[A-Za-zÄÖÜäöüß]{10,}", raw_w):
        return []
    wl = raw_w.lower()
    wf = norm_text(wl)
    if len(wf) < 10:
        return []
    # Build brain-local root set (tags, tag synonyms, page aliases/titles/summaries) — zero hardcoded domain lists
    roots = {}
    for k in (canon or ()):
        kn = norm_text(k).strip()
        if len(kn) >= 4 and kn.isalpha() and kn not in PROMPT_STOPWORDS:
            roots[kn] = k
    for rel, e in (idx or {}).items():
        if rel.startswith(("_", "journal/")):
            continue
        blob = " ".join([
            str(e.get("title") or ""),
            str(e.get("summary") or ""),
            " ".join(str(a) for a in (e.get("aliases") or ())),
        ])
        for tok in re.findall(r"[A-Za-zÄÖÜäöüß]{4,}", blob):
            tl = tok.lower()
            tn = norm_text(tl)
            if tn not in PROMPT_STOPWORDS and tl not in PROMPT_STOPWORDS:
                roots.setdefault(tn, tl)
                # Also index singular stem for common German -en/-n/-e plurals (e.g. versicherungen -> versicherung)
                if len(tn) >= 7 and tn.endswith("en"):
                    stem = tn[:-2]
                    if len(stem) >= 5 and stem not in PROMPT_STOPWORDS:
                        roots.setdefault(stem, tl[:-2] if tl.endswith("en") else stem)

    def _deumlaut_cands(s_norm):
        cands = [s_norm]
        for u_from, u_to in (("aeu", "au"), ("ae", "a"), ("oe", "o"), ("ue", "u")):
            if u_from in s_norm:
                cands.append(s_norm.replace(u_from, u_to, 1))
        return cands

    matched = []
    for rn, orig in roots.items():
        if rn == wf or len(rn) >= len(wf) - 2:
            continue
        if len(rn) >= 5 and wf.startswith(rn):
            matched.append((len(rn), orig))
            rem = wf[len(rn):]
            for rem_c in ([rem] + ([rem[1:]] if rem.startswith(("s", "n")) and len(rem) >= 6 else [])):
                if rem_c in roots:
                    matched.append((len(rem_c), roots[rem_c]))
                    break
        elif len(rn) >= 5 and wf.endswith(rn):
            matched.append((len(rn), orig))
            rem = wf[:-len(rn)]
            # Strip German Fugenlaut (-s-, -es-, -n-, -en-, -er-, -e-) & umlaut-plural stems from prefix remainder
            rem_cands = []
            for base_r in [rem] + ([rem[:-2]] if rem.endswith(("es", "en", "er")) and len(rem) >= 6 else []) + ([rem[:-1]] if rem.endswith(("s", "n", "e")) and len(rem) >= 5 else []):
                for dc in _deumlaut_cands(base_r):
                    if dc not in rem_cands:
                        rem_cands.append(dc)
            found_rem = False
            for rc in rem_cands:
                if len(rc) >= 4 and rc in roots:
                    matched.append((len(rc), roots[rc]))
                    found_rem = True
                    break
            # 3-part compounds (e.g. "Privathaftpflichtversicherung" -> rem="privathaftpflicht" ends with "haftpflicht")
            if not found_rem and len(rem) >= 8:
                best_sub = None
                for rn2, orig2 in roots.items():
                    if len(rn2) >= 5 and rn2 != rn:
                        if any(rc.endswith(rn2) or rc.startswith(rn2) for rc in rem_cands):
                            if best_sub is None or len(rn2) > best_sub[0]:
                                best_sub = (len(rn2), orig2)
                if best_sub:
                    matched.append(best_sub)

    # Interior root fallback for 3+ part compounds with no edge root match (e.g. "Straßenverkehrsordnung" -> "verkehr")
    if not matched and len(wf) >= 14:
        for rn, orig in roots.items():
            if len(rn) >= 6 and rn in wf and rn != wf:
                pos = wf.find(rn)
                if pos >= 3 and pos + len(rn) <= len(wf) - 3:
                    matched.append((len(rn), orig))

    matched.sort(key=lambda kv: (-kv[0], kv[1]))
    out = []
    seen = set()
    for _ln, term in matched:
        tn = norm_text(term)
        if tn not in seen and not any(tn in s_old for s_old in seen):
            seen.add(tn)
            out.append(term)
            if len(out) >= 3:
                break
    return out


def search_pages(brain, terms, idx=None, tag_vocab_map=None, skip_pages=None, limit=12, text_search=True, db_path=None):
    """Pure-Stdlib 4-signal Reciprocal Rank Fusion (RRF) + Temporal Decay search.

    Combines:
      0. Frontmatter/tag-synonym/alias/title/phrase lexical relevance
      1. SQLite FTS5 `unicode61` BM25
      2. SQLite FTS5 `trigram` (German compounds & substrings)
      3. Graph Centrality (incoming non-tree backlinks from `edges`)
      4. Temporal Recency (`verified:` / `mtime` decay protecting canonical pages from old journal logs)
    """
    if idx is None:
        idx = sync_index(brain, db_path=db_path)
    vocab = tag_vocab_map or {}
    skip = set(skip_pages or ()) | {"tags.md", "settings.md"}
    words, phrases = _tokenize_search_terms(terms)
    if not words:
        return [], []

    canon = {}
    for tag, syns in vocab.items():
        for w in [tag] + list(syns):
            canon[w.lower()] = tag.lower()

    lex_scores, why = {}, {}
    word_lex_hits = {}

    def _score_lex_word(raw_w, weight=1.0, track_key=None):
        w = raw_w.lower()
        wf = norm_text(w)
        key_w = track_key or w
        short_rx = re.compile(r"(?<![a-z0-9äöüß])" + re.escape(w)) if len(w) <= 4 else None
        short_rx_f = re.compile(r"(?<![a-z0-9])" + re.escape(wf)) if (short_rx is not None and wf != w) else None

        def _hit(hay, hay_f):
            if short_rx is not None:
                if short_rx.search(hay):
                    return True
                if short_rx_f is not None and short_rx_f.search(hay_f):
                    return True
                return False
            return (w in hay) or (wf in hay_f)

        for rel, e in idx.items():
            if rel.startswith("_") or rel in skip:
                continue
            hay_title = (e.get("title") or "").lower()
            hay_sum = (e.get("summary") or "").lower()
            aliases = [a.lower() for a in e.get("aliases", [])]
            page_tags = {canon.get(t.lower(), t.lower()) for t in e.get("tags", [])}
            pts = 0.0
            if canon.get(w, w) in page_tags or canon.get(wf, wf) in page_tags:
                pts += 8.0
            if any(_hit(a, norm_text(a)) for a in aliases):
                pts += 6.0
            if _hit(hay_title, norm_text(hay_title)):
                pts += 5.0
            if _hit(hay_sum, norm_text(hay_sum)):
                pts += 3.0
            rel_l = rel.lower()
            if _hit(rel_l, norm_text(rel_l)):
                pts += 1.5
            if pts > 0:
                lex_scores[rel] = lex_scores.get(rel, 0.0) + pts * weight
                why.setdefault(rel, set()).add(key_w)
                word_lex_hits.setdefault(key_w, set()).add(rel)

    for rel, e in idx.items():
        if rel.startswith("_") or rel in skip:
            continue
        hay_title = (e.get("title") or "").lower()
        hay_sum = (e.get("summary") or "").lower()
        aliases = [a.lower() for a in e.get("aliases", [])]
        for ph in phrases:
            pl = ph.lower()
            pf = norm_text(pl)
            p_pts = 0.0
            if any(pl in a or pf in norm_text(a) for a in aliases):
                p_pts += 7.0
            if pl in hay_title or pf in norm_text(hay_title):
                p_pts += 6.0
            if pl in hay_sum or pf in norm_text(hay_sum):
                p_pts += 3.5
            if p_pts > 0:
                lex_scores[rel] = lex_scores.get(rel, 0.0) + p_pts
                why.setdefault(rel, set()).add(pl)
    for raw_w in words:
        _score_lex_word(raw_w, weight=1.0)

    fts_scores, tri_scores, in_deg = {}, {}, {}
    unmatched_long_words = []
    if text_search:
        conn = open_graph_db(brain, db_path)
        try:
            trigram_row = conn.execute("SELECT val FROM meta WHERE key='has_trigram'").fetchone()
            has_trigram = bool(trigram_row and trigram_row["val"] == "1")
            for raw_w in words:
                w = raw_w.lower()
                f_hits, t_hits = _query_split_signals(conn, raw_w, has_trigram=has_trigram)
                word_direct_hits = set(word_lex_hits.get(w, ()))
                for rel, sc in f_hits.items():
                    if rel in idx and not rel.startswith("_") and rel not in skip:
                        fts_scores[rel] = fts_scores.get(rel, 0.0) + sc
                        why.setdefault(rel, set()).add(w)
                        word_direct_hits.add(rel)
                # Suppress short (<=4 char) mid-word trigram infix noise (e.g. "Robi" -> "anaerobic")
                # whenever lexical or whole-word/prefix FTS5 already matched; preserve >=5-char compounds & 0-hit fallback.
                allow_tri = (len(re.sub(r"\s+", "", raw_w)) >= 5) or (not word_direct_hits)
                if allow_tri:
                    for rel, sc in t_hits.items():
                        if rel in idx and not rel.startswith("_") and rel not in skip:
                            tri_scores[rel] = tri_scores.get(rel, 0.0) + sc
                            why.setdefault(rel, set()).add(w)
                            word_direct_hits.add(rel)
                if len(raw_w) >= 10 and not any(not is_folder_hub(r) for r in word_direct_hits):
                    unmatched_long_words.append(raw_w)

            # Compound decomposition fallback for zero-non-hub-hit >=10-char German/compound words
            for raw_w in unmatched_long_words:
                sub_terms = _decompose_compound_subterms(raw_w, canon, idx)
                for st in sub_terms:
                    st_l = st.lower()
                    _score_lex_word(st, weight=0.7, track_key=st_l)
                    sf_hits, _st_hits = _query_split_signals(conn, st, has_trigram=False)
                    for rel, sc in sf_hits.items():
                        if rel in idx and not rel.startswith("_") and rel not in skip:
                            fts_scores[rel] = fts_scores.get(rel, 0.0) + sc * 0.7
                            why.setdefault(rel, set()).add(st_l)

            cands_all = set(lex_scores) | set(fts_scores) | set(tri_scores)
            if cands_all:
                c_list = list(cands_all)
                for start_i in range(0, len(c_list), 200):
                    chunk = c_list[start_i:start_i + 200]
                    ph = ",".join("?" for _ in chunk)
                    for row in conn.execute(
                        f"SELECT dst, COUNT(DISTINCT src) AS cnt FROM edges WHERE kind != 'tree' AND dst IN ({ph}) GROUP BY dst",
                        tuple(chunk),
                    ):
                        if int(row["cnt"]) > 0:
                            in_deg[row["dst"]] = float(row["cnt"])
        finally:
            conn.close()
    else:
        for raw_w in words:
            if len(raw_w) >= 10 and not any(not is_folder_hub(r) for r in word_lex_hits.get(raw_w.lower(), ())):
                for st in _decompose_compound_subterms(raw_w, canon, idx):
                    _score_lex_word(st, weight=0.7, track_key=st.lower())

    candidates = set(lex_scores) | set(fts_scores) | set(tri_scores)
    if not candidates:
        return [], []

    today_d = dt.date.today()
    now_ts = time.time()
    rec_scores = {rel: _temporal_recency_score(rel, idx.get(rel), today_d, now_ts) for rel in candidates}

    lex_ranks = _to_ranks(lex_scores)
    fts_ranks = _to_ranks(fts_scores)
    tri_ranks = _to_ranks(tri_scores)
    cent_ranks = _to_ranks(in_deg)
    rec_ranks = _to_ranks(rec_scores)

    rrf_k = 60.0
    final_scores = {}
    for rel in candidates:
        s = 0.0
        if rel in lex_ranks:
            s += 2.2 / (rrf_k + lex_ranks[rel])
        if rel in fts_ranks:
            s += 1.5 / (rrf_k + fts_ranks[rel])
        if rel in tri_ranks:
            s += 1.0 / (rrf_k + tri_ranks[rel])
        if rel in cent_ranks:
            s += 0.45 / (rrf_k + cent_ranks[rel])
        if rel in rec_ranks:
            s += 0.45 / (rrf_k + rec_ranks[rel])
        # Multi-term coverage bonus + gentle canonical preference over old journal logs
        s += 0.025 * len(why.get(rel, ()))
        if rel.startswith("journal/"):
            s *= (0.72 + 0.28 * min(1.0, rec_scores.get(rel, 0.0) / 0.68))
        final_scores[rel] = s

    ranked = sorted(candidates, key=lambda r: (-final_scores[r], -len(why.get(r, ())), r))[:limit]
    neighbors = expand_1hop_neighbors(brain, ranked[:3], skip_pages=skip | set(ranked), max_neighbors=3, db_path=db_path) if text_search and ranked else []
    return ranked, neighbors


_PROMPT_UNIT_RE = re.compile(
    r"^\d+(?:[.,]\d+)?(?:ms|s|m|h|d|w|mo|yr|j|px|pt|em|rem|vh|vw|gb|mb|kb|tb|hz|khz|mhz|ghz|fps|nm|mm|cm|km|kg|g|mg|ml|l|kw|kwh|wh|mah|bar|psi|rpm|v|a|c|k|x|eur|usd|chf|gbp|st|nd|rd|th)$",
    re.IGNORECASE,
)


def compute_prompt_hints(brain, prompt, idx, tag_vocab_map, vocab_terms, skip_pages, max_hints=3, max_df_share=0.6, db_path=None):
    """Surgical, zero-noise prompt lead detector (`PreInvocation` / `UserPromptSubmit`).

    Matches ONLY explicit named entities (`people/`, titles, `aliases:`, glossary), alphanumeric IDs/tickers,
    and concrete domain tag synonyms. Full-text FTS5/trigram search and 1-hop graph expansion stay strictly
    on-demand in `atlas.py find`, `atlas.py where`, and `atlas.py context` (Agentic Pull, Charter §1.4).
    """
    skip = set(skip_pages or ()) | {"ROUTER.md", "INDEX.md", "tags.md", "settings.md"}
    low = norm_text(prompt)
    comp = re.sub(r"[^a-z0-9]", "", low)
    cands = {}

    generic_single = PROMPT_STOPWORDS | {
        "readme", "overview", "index", "router", "settings", "atlas", "system",
        "wissensdatenbank", "datenbank", "uebersicht", "übersicht", "leitfaden", "protokoll", "checkliste",
        "dokumente", "unterlagen", "alltag", "wissen", "technik", "karriere", "unternehmertum",
        "allgemein", "general", "sonstiges", "misc", "files", "archive", "archiv", "template", "vorlage",
    }

    # 1. Known vocabulary entities (people, specific titles, explicit aliases, glossary terms)
    for t, dst_hint in (vocab_terms or {}).items():
        tl = norm_text(t).strip()
        if not tl or len(tl) < 3:
            continue
        is_single_word = " " not in tl and "-" not in tl
        is_person = str(dst_hint or "").startswith("people/")
        if is_single_word and not is_person and (tl in generic_single or str(t).lower() in generic_single):
            continue
        if re.search(r"(?<![\w-])" + re.escape(tl) + r"(?![\w-])", low):
            cands[t] = True
        elif len(tl) >= 5 and re.search(r"(?<![\w-])" + re.escape(tl) + r"[a-z]{4,}(?![\w-])", low):
            cands[t] = True
        elif len(re.sub(r"[^a-z0-9]", "", tl)) >= 6 and re.sub(r"[^a-z0-9]", "", tl) in comp:
            cands[t] = True

    # 2. Alphanumeric IDs & >=6-digit numeric contract/policy IDs (e.g. DBX0AN, C24, IB-88663, K52-2683649, OE-LJ111E, 1520815831)
    for m in re.finditer(r"\b(?=[A-Za-z0-9./:-]*\d)[A-Za-z0-9][A-Za-z0-9./:-]{1,}[A-Za-z0-9]\b", prompt):
        tok = m.group(0)
        # Skip ISO & localized dates (2027-01-01, 01.01.2027, 01.01.27, 11/2026, 2027)
        if re.match(r"^(?:19|20)\d{2}(?:[-./]\d{1,2}(?:[-./]\d{1,2})?)?$", tok):
            continue
        if re.match(r"^\d{1,2}[./-]\d{1,2}(?:[./-](?:\d{2}|\d{4}))?$", tok):
            continue
        # Skip formatted prices / decimals / thousands (e.g. 8.499, 1.498,76, 4,90)
        if re.match(r"^\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{1,2})?$", tok) or re.match(r"^\d+[.,]\d+$", tok):
            continue
        has_alpha = bool(re.search(r"[A-Za-z]", tok))
        digits_only = re.sub(r"\D", "", tok)
        if has_alpha:
            if _PROMPT_UNIT_RE.match(tok):
                continue
            cands.setdefault(tok, False)
        elif tok.isdigit() and len(digits_only) >= 6:
            cands.setdefault(tok, False)

    # 3. Concrete domain tag & tag-synonym hits (skip structural/meta tags handled by dedicated routers)
    tag_ignore = {
        "atlas", "system", "self", "log", "learned", "project", "preference",
        "wissen", "calendar", "kalender", "mail", "sport", "coach",
    }
    canon = {s.lower(): t.lower() for t, syns in (tag_vocab_map or {}).items() for s in syns}
    tag_leaves, tag_hubs = {}, {}
    for tag, syns in (tag_vocab_map or {}).items():
        if tag.lower() in tag_ignore:
            continue
        for word in [tag] + list(syns):
            nw = norm_text(word).strip()
            if len(nw) < 3 or nw in generic_single or word.lower() in generic_single or nw in tag_ignore:
                continue
            tag_pat = (
                r"(?:(?<![\w-])|[a-z]{3,})" + re.escape(nw) + r"(?![\w-])"
                if len(nw) >= 5 else
                r"(?<![\w-])" + re.escape(nw) + r"(?![\w-])"
            )
            if re.search(tag_pat, low):
                tag_leaves[tag] = [
                    r for r, e in idx.items()
                    if r not in skip and not r.startswith("_") and not is_folder_hub(r)
                    and tag in {canon.get(t, t) for t in e.get("tags", [])}
                ]
                tag_hubs[tag] = [
                    r for r, e in idx.items()
                    if r not in skip and is_folder_hub(r) and "/" in r
                    and not r.startswith(_SYSTEM_REL_PREFIXES)
                    and r not in ("people/README.md", "projects/README.md", "howto/README.md")
                    and tag in {canon.get(t, t) for t in e.get("tags", [])}
                ]
                break

    if not cands and not tag_leaves and not tag_hubs:
        return [], []

    n = max(len(idx), 1)
    max_df = max(3, int(math.ceil(max_df_share * n)))
    scores, hits = {}, {}

    if cands:
        conn = open_graph_db(brain, db_path)
        try:
            trigram_row = conn.execute("SELECT val FROM meta WHERE key='has_trigram'").fetchone()
            has_trigram = bool(trigram_row and trigram_row["val"] == "1")
            ordered_cands = sorted(cands.items(), key=lambda kv: (0 if kv[0] in vocab_terms else 1, -len(kv[0])))[:12]
            for term, word_only in ordered_cands:
                # Direct target page from `_vocab` gets exact surgical priority without FTS fan-out noise
                target_rel = vocab_terms.get(term)
                if target_rel and target_rel in idx and target_rel not in skip and not target_rel.startswith("_"):
                    scores[target_rel] = scores.get(target_rel, 0.0) + 12.0
                    hits.setdefault(target_rel, set()).add(term)
                    if target_rel != "glossary.md":
                        continue
                matched = query_term_matches(conn, term, has_trigram=has_trigram, exact_word=word_only and len(term) <= 3)
                matched = {
                    p: s for p, s in matched.items()
                    if p in idx and p not in skip and not p.startswith("_")
                    and not p.startswith(("journal/", "skills/")) and not is_folder_hub(p)
                }
                if not matched or len(matched) > max_df:
                    continue
                idf = math.log(1 + n / len(matched))
                for rel, bm_s in matched.items():
                    mult = 1.3 if (is_user_knowledge_rel(rel) or rel in ("calendar/README.md", "glossary.md")) else 1.0
                    scores[rel] = scores.get(rel, 0.0) + idf * (1.0 + math.log(1.0 + bm_s)) * mult
                    hits.setdefault(rel, set()).add(term)
        finally:
            conn.close()

    for tag, leaves in tag_leaves.items():
        hubs = tag_hubs.get(tag, [])
        if not leaves and not hubs:
            continue
        if not hubs and len(leaves) > max_df:
            continue
        idf = math.log(1 + n / max(len(leaves), 1))
        # Reinforce any leaf already matched via explicit entity/ID
        matched_any_leaf = False
        for rel in leaves:
            if rel in scores:
                scores[rel] += 1.0 * idf
                hits.setdefault(rel, set()).add("#" + tag)
                matched_any_leaf = True
        if matched_any_leaf:
            continue
        # Broad domain query (>= 3 leaves under this tag) -> route to canonical Area Hub README instead of alphabetical leaf lottery
        if len(leaves) >= 3 and hubs:
            for h_rel in hubs:
                scores[h_rel] = scores.get(h_rel, 0.0) + 2.5 * idf
                hits.setdefault(h_rel, set()).add("#" + tag)
        else:
            for rel in leaves:
                scores[rel] = scores.get(rel, 0.0) + 1.5 * idf
                hits.setdefault(rel, set()).add("#" + tag)

    ranked = sorted(scores, key=lambda r: (-scores[r], r))[:max_hints]
    direct = [(rel, idx.get(rel, {}).get("summary", ""), sorted(hits[rel], key=str.lower)[:4]) for rel in ranked]
    return direct, []


# ---------------------------------------------------------------- Entity Lexicon & Retroactive Linking (`atlas.py link`)

def build_entity_lexicon(brain, idx=None):
    """Build unambiguous canonical entity lexicon from `people/*.md`, `projects/**`, and leaf `areas/**/*.md`.

    Returns `(lexicon, ambiguous)` where:
      - `lexicon`: `{lower_term: (dst_rel, canonical_term)}`
      - `ambiguous`: `{lower_term: [dst_rel1, dst_rel2, ...]}`
    """
    if idx is None:
        idx = sync_index(brain)
    candidates = {}  # lower_term -> set of (dst_rel, display_term)

    for rel, e in sorted(idx.items()):
        if rel.startswith("_") or is_folder_hub(rel):
            continue
        is_person = rel.startswith("people/") and rel.count("/") == 1
        is_project = rel.startswith("projects/") and (
            (rel.count("/") == 2 and rel.endswith("/README.md")) or (rel.count("/") == 1 and rel.endswith(".md"))
        )
        is_knowledge_leaf = (
            is_user_knowledge_rel(rel)
            and not rel.startswith(("people/", "projects/", "howto/", "self/", "coach/"))
            and "/files/" not in rel
            and rel.endswith(".md")
            and not is_folder_hub(rel)
        )
        if not (is_person or is_project or is_knowledge_leaf):
            continue

        surface_forms = []
        ct = clean_entity_title(e.get("title", ""), rel)
        if ct:
            surface_forms.append(ct)
        for alias in e.get("aliases", []):
            a_clean = str(alias).strip()
            if a_clean:
                surface_forms.append(a_clean)

        for form in surface_forms:
            f = re.sub(r"\s+", " ", form).strip()
            if len(f) < 4 or len(f) > 80:
                continue
            if any(ch in f for ch in ("\n", "\r", "[", "]", "(", ")", "<", ">", "`")):
                continue
            if re.match(r"^(?:\d+|\d{4}-\d{2}-\d{2})$", f):
                continue
            low = f.lower()
            if low in LINK_STOPWORDS or low in PROMPT_STOPWORDS:
                continue
            candidates.setdefault(low, set()).add((rel, f))

    lexicon = {}
    ambiguous = {}
    for low, pairs in candidates.items():
        rels = sorted({r for r, _f in pairs})
        if len(rels) == 1:
            disp = sorted(pairs)[0][1]
            lexicon[low] = (rels[0], disp)
        else:
            ambiguous[low] = rels
    return lexicon, ambiguous


def _compile_lexicon_regex(lexicon):
    if not lexicon:
        return None
    # Longest terms first so "Max Mustermann" wins over "Mustermann"
    ordered = sorted(lexicon.keys(), key=lambda s: (-len(s), s))
    alt = "|".join(re.escape(k) for k in ordered)
    return re.compile(rf"(?<![\w/.-])({alt})(?!\.\w)(?![\w/-])", re.IGNORECASE)


def scan_retroactive_links(brain, idx=None, db_path=None):
    """Scan existing brain for unlinked canonical entity mentions and unlinked literal `brain/` paths in `journal/`."""
    if idx is None:
        idx = sync_index(brain, db_path=db_path)
    lexicon, ambiguous = build_entity_lexicon(brain, idx)
    lex_rx = _compile_lexicon_regex(lexicon)

    conn = open_graph_db(brain, db_path)
    try:
        existing_body_edges = {
            (r["src"], r["dst"]) for r in conn.execute("SELECT src, dst FROM edges WHERE kind IN ('body', 'journal')")
        }
        existing_rel_edges = {
            (r["src"], r["dst"]) for r in conn.execute("SELECT src, dst FROM edges WHERE kind = 'related'")
        }
    finally:
        conn.close()

    known_md = {r for r in idx if r.lower().endswith(".md")}
    rel_lower = {r.lower(): r for r in known_md}

    mentions = {}       # src_rel -> list of {"start", "end", "matched", "dst", "line", "snippet", "has_body", "has_related"}
    journal_paths = {}  # j_rel -> list of {"start", "end", "raw", "label", "dst", "href", "line"}

    for src_rel in sorted(known_md):
        if not (is_user_knowledge_rel(src_rel) or src_rel.startswith("journal/")) or is_folder_hub(src_rel):
            continue
        full = os.path.join(brain, src_rel)
        try:
            with open(full, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue

        # 1. Journal literal file paths (both bare `areas/x.md` and backticked `` `areas/x.md` ``)
        if src_rel.startswith("journal/"):
            masked_j = mask_prose_for_mentions(text, mask_inline_code=False)
            j_hits = []
            for m in BRAIN_PATH_RX.finditer(masked_j):
                orig_slice = text[m.start():m.end()]
                tick = m.group(1)
                raw_p = m.group(2)
                clean_p = raw_p[6:] if raw_p.startswith("brain/") else raw_p
                dst = clean_p if clean_p in known_md else rel_lower.get(clean_p.lower())
                if not dst or dst == src_rel:
                    continue
                href = fwd(os.path.relpath(os.path.join(brain, dst), os.path.join(brain, os.path.dirname(src_rel))))
                j_hits.append({
                    "start": m.start(),
                    "end": m.end(),
                    "raw": orig_slice,
                    "label": raw_p,
                    "tick": tick,
                    "dst": dst,
                    "href": href,
                    "line": masked_j[:m.start()].count("\n") + 1,
                })
            if j_hits:
                journal_paths[src_rel] = j_hits

        # 2. Canonical entity mentions in prose (skip pure auto-generated daily logs for inline/related entity backfill)
        if lex_rx and not is_daily_log_file(src_rel):
            masked_p = mask_prose_for_mentions(text, mask_inline_code=True)
            seen_dsts = set()
            page_hits = []
            for m in lex_rx.finditer(masked_p):
                key = m.group(1).lower()
                info = lexicon.get(key)
                if not info:
                    continue
                dst_rel, _disp = info
                if dst_rel == src_rel or dst_rel in seen_dsts:
                    continue
                seen_dsts.add(dst_rel)
                matched_orig = text[m.start():m.end()]
                page_hits.append({
                    "start": m.start(),
                    "end": m.end(),
                    "matched": matched_orig,
                    "dst": dst_rel,
                    "line": masked_p[:m.start()].count("\n") + 1,
                    "snippet": _line_context(text, m.start()),
                    "has_body": (src_rel, dst_rel) in existing_body_edges,
                    "has_related": (src_rel, dst_rel) in existing_rel_edges,
                })
            if page_hits:
                mentions[src_rel] = page_hits

    return {
        "lexicon_size": len(lexicon),
        "ambiguous_skipped": len(ambiguous),
        "mentions": mentions,
        "journal_paths": journal_paths,
    }


def _add_frontmatter_related(text, new_rels):
    """Idempotently add canonical `new_rels` into YAML frontmatter `related:` without touching body prose."""
    if not new_rels or not text.startswith("---"):
        return text, 0
    end = text.find("\n---", 3)
    if end < 0:
        return text, 0
    fm = parse_frontmatter(text)
    cur_list = [str(x).strip() for x in as_list(fm.get("related")) if str(x).strip()]
    to_add = [r for r in new_rels if r not in cur_list]
    if not to_add:
        return text, 0

    merged = cur_list + to_add
    head = text[:end]
    tail = text[end:]

    # Case 1: existing inline `related: [...]` or `related: val`
    m_inline = re.search(r"(?m)^related\s*:\s*\[[^\n]*\]\s*$", head)
    if m_inline:
        new_line = "related: [" + ", ".join(merged) + "]"
        head = head[:m_inline.start()] + new_line + head[m_inline.end():]
        return head + tail, len(to_add)

    # Case 2: existing block `related:` list
    m_block = re.search(r"(?m)^related\s*:\s*$(?:\n[ \t]*-\s+.*$)*", head)
    if m_block:
        added_lines = "".join(f"\n  - {r}" for r in to_add)
        head = head[:m_block.end()] + added_lines + head[m_block.end():]
        return head + tail, len(to_add)

    # Case 3: single scalar `related: foo`
    m_scalar = re.search(r"(?m)^related\s*:\s*\S+.*$", head)
    if m_scalar:
        new_line = "related: [" + ", ".join(merged) + "]"
        head = head[:m_scalar.start()] + new_line + head[m_scalar.end():]
        return head + tail, len(to_add)

    # Case 4: no `related:` key yet -> append before closing `\n---`
    new_line = "\nrelated: [" + ", ".join(merged) + "]"
    return head + new_line + tail, len(to_add)


def _atomic_write_text(path, text):
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def apply_retroactive_links(brain, do_journals=False, do_related=False, do_inline=False, execute=False, db_path=None):
    """Execute or preview retroactive wiki-linking across `journal/` paths, `related:` frontmatter, and inline prose."""
    idx = sync_index(brain, db_path=db_path)
    scan = scan_retroactive_links(brain, idx=idx, db_path=db_path)
    actions = []
    files_changed = 0
    links_added = 0

    if do_journals:
        for j_rel, hits in sorted(scan["journal_paths"].items()):
            full = os.path.join(brain, j_rel)
            try:
                with open(full, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            new_text = text
            for h in sorted(hits, key=lambda x: x["start"], reverse=True):
                href_enc = h["href"].replace(" ", "%20")
                repl = f"[{h['label']}]({href_enc})"
                new_text = new_text[:h["start"]] + repl + new_text[h["end"]:]
            if new_text != text:
                files_changed += 1
                links_added += len(hits)
                actions.append(f"journal {j_rel}: link {len(hits)} path(s)")
                if execute:
                    _atomic_write_text(full, new_text)

    if do_related or do_inline:
        for src_rel, hits in sorted(scan["mentions"].items()):
            unlinked_body = [h for h in hits if not h["has_body"]]
            unlinked_rel = [h for h in hits if not h["has_related"] and not h["has_body"]]
            if not ((do_inline and unlinked_body) or (do_related and unlinked_rel)):
                continue
            full = os.path.join(brain, src_rel)
            try:
                with open(full, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            new_text = text
            c_inline = 0
            c_rel = 0

            # Apply inline prose replacements first (before frontmatter changes shift body offsets!)
            if do_inline and unlinked_body:
                non_overlapping = []
                last_end = -1
                for h in sorted(unlinked_body, key=lambda x: x["start"]):
                    if h["start"] >= last_end:
                        non_overlapping.append(h)
                        last_end = h["end"]
                for h in reversed(non_overlapping):
                    href = fwd(
                        os.path.relpath(os.path.join(brain, h["dst"]), os.path.join(brain, os.path.dirname(src_rel)))
                    ).replace(" ", "%20")
                    repl = f"[{h['matched']}]({href})"
                    new_text = new_text[:h["start"]] + repl + new_text[h["end"]:]
                    c_inline += 1

            if do_related and unlinked_rel:
                new_text, c_rel = _add_frontmatter_related(new_text, [h["dst"] for h in unlinked_rel])

            if new_text != text:
                files_changed += 1
                links_added += c_inline + c_rel
                parts = []
                if c_inline:
                    parts.append(f"{c_inline} inline")
                if c_rel:
                    parts.append(f"{c_rel} related:")
                actions.append(f"page {src_rel}: {', '.join(parts)}")
                if execute:
                    _atomic_write_text(full, new_text)

    if execute and files_changed:
        sync_index(brain, db_path=db_path)

    return {
        "scan": scan,
        "actions": actions,
        "files_changed": files_changed,
        "links_added": links_added,
    }


# ---------------------------------------------------------------- Wikilink Compiler & Graph Check

def compile_wikilinks_in_text(brain, src_rel, text, known_md, rel_lower, by_stem, by_name, headings_by_rel):
    """Compile unambiguous `[[Target#Section|Label]]` outside code blocks into relative `[Label](../path.md#sec)`."""
    masked = mask_all_code(text)
    matches = list(WIKILINK_RX.finditer(masked))
    if not matches:
        return text, 0, [], []

    new_text = text
    compiled = 0
    unresolved = []
    ambiguous = []

    for m in reversed(matches):
        raw_inner = text[m.start() + 2:m.end() - 2].strip()
        if not raw_inner or "<" in raw_inner:
            continue
        # Ignore array-like numeric literals just in case (`[[0, 1]]`)
        if re.match(r"^[\d\s,.;:-]+$", raw_inner):
            continue
        if "|" in raw_inner:
            target_part, label_part = raw_inner.split("|", 1)
            label_part = label_part.strip()
        else:
            target_part, label_part = raw_inner, None

        dst, sec_raw, cands = _resolve_target_internal(
            target_part, src_rel, known_md, rel_lower, by_stem, by_name
        )
        if dst is None:
            if len(cands) > 1:
                ambiguous.append((raw_inner, cands))
            else:
                unresolved.append(raw_inner)
            continue

        anchor = ""
        if sec_raw:
            slug = slugify_heading(sec_raw)
            page_anchors = headings_by_rel.get(dst, {})
            if slug in page_anchors:
                anchor = slug
            else:
                # Match by case-insensitive heading title if exact slug differs
                for anc, htitle in page_anchors.items():
                    if htitle.lower() == sec_raw.lower():
                        anchor = anc
                        break
                if not anchor:
                    anchor = slug

        if dst == src_rel and anchor:
            href = f"#{anchor}"
        else:
            rel_url = fwd(os.path.relpath(os.path.join(brain, dst), os.path.join(brain, os.path.dirname(src_rel)))).replace(" ", "%20")
            href = f"{rel_url}#{anchor}" if anchor else rel_url

        if label_part:
            label = label_part
        else:
            clean_t = target_part.strip()
            if clean_t.startswith("#"):
                label = clean_t[1:].strip()
            else:
                label = clean_t

        repl = f"[{label}]({href})"
        new_text = new_text[:m.start()] + repl + new_text[m.end():]
        compiled += 1

    return new_text, compiled, list(reversed(unresolved)), list(reversed(ambiguous))


def auto_heal_pages(brain, dirty_rels, tag_vocab_map=None, db_path=None):
    """Zero-token background integrity pass for newly created/modified `.md` pages (`Stop` hook).

    1. Syncs `index.sqlite` so new pages exist in the lookup table.
    2. Compiles unambiguous `[[Target#Section|Label]]` wikilinks outside code blocks into relative Markdown links.
    3. Normalizes YAML frontmatter tag synonyms (`tags: [kfz]` -> `tags: [auto]`) against `tags.md`.
    4. Adds safe `related:` frontmatter edges when unambiguous canonical entities are mentioned in prose.
    5. Re-syncs `index.sqlite` if any file was updated.
    """
    clean_rels = []
    for r in dirty_rels or ():
        rn = fwd(r).lstrip("./")
        if not rn.lower().endswith(".md"):
            continue
        if rn.startswith(("_atlas/", "_secrets/", "_archive/", "inbox/")) or is_daily_log_file(rn):
            continue
        full = os.path.join(brain, *rn.split("/"))
        if os.path.isfile(full):
            clean_rels.append(rn)
    if not clean_rels:
        return 0

    idx = sync_index(brain, budget=1.5, db_path=db_path)
    known_md = set(idx.keys())
    rel_lower, by_stem, by_name = _build_lookup_maps(known_md, idx)
    lexicon, _ = build_entity_lexicon(brain, idx=idx)
    lex_rx = _compile_lexicon_regex(lexicon) if lexicon else None
    syn_to_tag = {
        s.lower(): tag.lower()
        for tag, syns in (tag_vocab_map or {}).items()
        for s in syns
        if s and s.lower() != tag.lower()
    }

    headings_by_rel = {}
    existing_edges = set()
    conn = open_graph_db(brain, db_path)
    try:
        for row in conn.execute("SELECT rel, anchor, title FROM headings"):
            headings_by_rel.setdefault(row["rel"], {})[row["anchor"]] = row["title"]
        for row in conn.execute("SELECT src, dst FROM edges WHERE kind IN ('body', 'related')"):
            existing_edges.add((row["src"], row["dst"]))
    finally:
        conn.close()

    healed_files = 0
    for rel in clean_rels:
        full = os.path.join(brain, *rel.split("/"))
        try:
            with open(full, encoding="utf-8", errors="replace") as fh:
                orig_text = fh.read()
        except OSError:
            continue
        new_text = orig_text

        if "[[" in new_text:
            new_text, _n_comp, _unres, _amb = compile_wikilinks_in_text(
                brain, rel, new_text, known_md, rel_lower, by_stem, by_name, headings_by_rel
            )

        if syn_to_tag and new_text.startswith("---"):
            new_text, _tag_changes = normalize_frontmatter_tags(new_text, syn_to_tag)

        if lex_rx and new_text.startswith("---") and not is_folder_hub(rel) and rel not in ("ROUTER.md", "INDEX.md", "settings.md", "tags.md", "glossary.md"):
            masked_p = mask_prose_for_mentions(new_text, mask_inline_code=True)
            rel_targets = []
            seen_d = set()
            for m in lex_rx.finditer(masked_p):
                info = lexicon.get(m.group(1).lower())
                if not info:
                    continue
                dst_rel, _disp = info
                if dst_rel == rel or dst_rel in seen_d or (rel, dst_rel) in existing_edges:
                    continue
                seen_d.add(dst_rel)
                rel_targets.append(dst_rel)
            if rel_targets:
                new_text, _c_rel = _add_frontmatter_related(new_text, rel_targets[:6])

        if new_text != orig_text:
            tmp = f"{full}.{os.getpid()}.tmp"
            try:
                with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(new_text)
                os.replace(tmp, full)
                healed_files += 1
            except OSError:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass

    if healed_files:
        sync_index(brain, budget=1.5, db_path=db_path)
    return healed_files


def _looks_like_local_source_path(s):
    val = str(s or "").strip()
    if not val or "<" in val or ">" in val:
        return False
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", val):  # URL scheme (https:, mailto:, etc.)
        return False
    if " " in val and not (val.startswith(("./", "../", "/", "~/")) or LOCAL_EXT_RX.search(val)):
        return False
    if val.startswith(("./", "../", "/", "~/")):
        return True
    if re.match(r"^(?:brain/)?(?:areas|projects|people|howto|self|inbox|journal|calendar|coach|files)/", val):
        return True
    return bool(LOCAL_EXT_RX.search(val))


def _source_exists(brain, root, page_rel, src_item):
    raw = str(src_item).strip()
    if raw.startswith("~/"):
        return os.path.exists(os.path.expanduser(raw))
    if os.path.isabs(raw):
        return os.path.exists(raw)
    clean = raw[6:] if raw.startswith("brain/") else raw
    for cand in (
        os.path.join(brain, os.path.dirname(page_rel), raw),
        os.path.join(brain, clean),
        os.path.join(root, raw),
    ):
        if os.path.exists(cand):
            return True
    return False


def validate_and_analyze_brain(brain, root, rels_map, idx=None, db_path=None):
    """Code-block-safe graph check for `atlas.py check` + repair plan for `check --fix`."""
    if idx is None:
        idx = sync_index(brain, db_path=db_path)

    conn = open_graph_db(brain, db_path)
    try:
        headings_by_rel = {}
        for row in conn.execute("SELECT rel, anchor, title FROM headings"):
            headings_by_rel.setdefault(row["rel"], {})[row["anchor"]] = row["title"]
        horiz_nodes = set()
        for row in conn.execute("SELECT src, dst FROM edges WHERE kind IN ('body', 'related')"):
            s, d = row["src"], row["dst"]
            if not is_folder_hub(s) and not is_folder_hub(d):
                horiz_nodes.add(s)
                horiz_nodes.add(d)
    finally:
        conn.close()

    known_md = set(rels_map.keys())
    rel_lower, by_stem, by_name = _build_lookup_maps(known_md, idx)
    by_base = {}
    for r in rels_map:
        by_base.setdefault(os.path.basename(r).lower(), []).append(r)

    graph = {}
    broken = []
    broken_anchors = []
    fixes = {}
    wikilink_files = {}  # rel -> new_text
    wikilink_count = 0
    ambiguous_wikilinks = []
    missing_sources = []
    stale_verified = []
    today = dt.date.today()

    for rel, full_p in sorted(rels_map.items()):
        try:
            with open(full_p, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue

        masked_code = mask_all_code(text)
        masked_fenced = mask_fenced_and_fm(text)
        targets = set()

        # 1. Standard Markdown links `[Label](target#anchor)` outside code blocks
        for m in LINK_RX.finditer(masked_code):
            orig = LINK_RX.match(text[m.start():m.end()])
            raw_href = (orig.group(2) if orig else m.group(2)).strip()
            if not raw_href or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw_href) or raw_href.startswith(("/", "~")) or "<" in raw_href:
                continue
            t, _, frag = raw_href.partition("#")
            if not t:
                if frag and not rel.startswith("_atlas/"):
                    slug = slugify_heading(frag)
                    if slug and slug not in headings_by_rel.get(rel, {}):
                        broken_anchors.append(f"{rel} -> #{frag}")
                continue
            t_dec = urllib.parse.unquote(t) if "%" in t else t
            tgt = fwd(os.path.normpath(os.path.join(os.path.dirname(rel), t_dec)))
            full = os.path.join(brain, tgt)
            if not os.path.exists(full):
                if not rel.startswith("_atlas/"):
                    broken.append(f"{rel} -> {t}")
                    cand = by_base.get(os.path.basename(t_dec).lower(), [])
                    if len(cand) == 1:
                        new_t = fwd(os.path.relpath(os.path.join(brain, cand[0]), os.path.join(brain, os.path.dirname(rel)))).replace(" ", "%20")
                        fixes.setdefault(rel, []).append((t, new_t))
            else:
                resolved_md = None
                if tgt.endswith(".md"):
                    resolved_md = tgt
                    targets.add(tgt)
                elif os.path.isdir(full) and os.path.isfile(os.path.join(full, "README.md")):
                    resolved_md = fwd(os.path.join(tgt, "README.md"))
                    targets.add(resolved_md)
                if frag and resolved_md and not rel.startswith("_atlas/"):
                    slug = slugify_heading(frag)
                    if slug and slug not in headings_by_rel.get(resolved_md, {}):
                        broken_anchors.append(f"{rel} -> {t}#{frag}")

        # 2. Inline backtick file paths (outside fenced code blocks)
        for m in TICK_RX.finditer(masked_fenced):
            t_rel = m.group(1)
            if t_rel.startswith("brain/"):
                t_rel = t_rel[6:]
            if os.path.exists(os.path.join(brain, t_rel)):
                targets.add(t_rel)

        # 3. Frontmatter `related:` targets count toward graph reachability
        e = idx.get(rel, {})
        for rel_ref in e.get("related", []):
            dst, _sec, _c = _resolve_target_internal(rel_ref, rel, known_md, rel_lower, by_stem, by_name)
            if dst:
                targets.add(dst)

        # 4. Explicit `[[Wikilink]]` compilation & validation (on grown pages)
        if not rel.startswith("_atlas/"):
            compiled_text, n_comp, unrel, ambig = compile_wikilinks_in_text(
                brain, rel, text, known_md, rel_lower, by_stem, by_name, headings_by_rel
            )
            if n_comp:
                wikilink_files[rel] = (compiled_text, n_comp)
                wikilink_count += n_comp
                # Also add compiled targets to reachability graph immediately
                for m_w in LINK_RX.finditer(mask_all_code(compiled_text)):
                    t_w = m_w.group(2).split("#")[0]
                    if t_w and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", t_w) and not t_w.startswith(("/", "~")):
                        tgt_w = fwd(os.path.normpath(os.path.join(os.path.dirname(rel), t_w)))
                        if tgt_w in known_md:
                            targets.add(tgt_w)
            for u in unrel:
                broken.append(f"{rel} -> [[{u}]]")
            for a_raw, a_cands in ambig:
                ambiguous_wikilinks.append(f"{rel} -> [[{a_raw}]] ({', '.join(a_cands[:4])})")

            # 5. Provenance `sources:` local path check
            for src_item in e.get("sources", []):
                if _looks_like_local_source_path(src_item) and not _source_exists(brain, root, rel, src_item):
                    missing_sources.append(f"{rel} -> {src_item}")

            # 6. Bi-temporal `verified:` staleness check (> 365 days, unless expired `valid_until` in the past)
            ver_str = e.get("verified", "")
            val_str = e.get("valid_until", "")
            expired = False
            if re.match(r"^\d{4}-\d{2}-\d{2}$", val_str):
                try:
                    if dt.date.fromisoformat(val_str) < today:
                        expired = True
                except ValueError:
                    pass
            if not expired and re.match(r"^\d{4}-\d{2}-\d{2}$", ver_str):
                try:
                    age_d = (today - dt.date.fromisoformat(ver_str)).days
                    if age_d > 365:
                        stale_verified.append(f"{rel} (verified {ver_str}, {age_d}d ago)")
                except ValueError:
                    pass

        graph[rel] = targets

    isolated = sorted(
        r for r in idx
        if is_user_knowledge_rel(r)
        and not r.startswith(("self/", "coach/"))
        and not is_folder_hub(r)
        and r not in horiz_nodes
    )

    return {
        "graph": graph,
        "broken": broken,
        "broken_anchors": broken_anchors,
        "fixes": fixes,
        "wikilink_files": wikilink_files,
        "wikilink_count": wikilink_count,
        "ambiguous_wikilinks": ambiguous_wikilinks,
        "missing_sources": missing_sources,
        "stale_verified": stale_verified,
        "isolated": isolated,
    }


# ---------------------------------------------------------------- `atlas.py graph` & `atlas.py context`

def resolve_page_ref(brain, target_ref, idx=None, db_path=None):
    """Resolve user/CLI target (`areas/x.md`, `brain/areas/x.md`, `Max Muster`, `bank#section`) -> `(rel, sec, cands)`."""
    if idx is None:
        idx = sync_index(brain, db_path=db_path)
    known_md = {r for r in idx if r.lower().endswith(".md")}
    rel_lower, by_stem, by_name = _build_lookup_maps(known_md, idx)
    return _resolve_target_internal(target_ref, "", known_md, rel_lower, by_stem, by_name)


def inspect_page_graph(brain, target_ref, idx=None, db_path=None, include_unlinked=True):
    """Return structured graph report (`page`, `outlinks`, `backlinks`, `unlinked_mentions`) for `atlas.py graph`."""
    if idx is None:
        idx = sync_index(brain, db_path=db_path)
    rel, _sec, cands = resolve_page_ref(brain, target_ref, idx=idx, db_path=db_path)
    if not rel:
        return {"error": f"Page not found or ambiguous: {target_ref}", "candidates": cands}

    conn = open_graph_db(brain, db_path)
    try:
        outlinks = [
            {"dst": r["dst"], "kind": r["kind"], "anchor": r["anchor"], "context": r["context"],
             "summary": idx.get(r["dst"], {}).get("summary", "")}
            for r in conn.execute(
                "SELECT dst, kind, anchor, context FROM edges WHERE src = ? ORDER BY CASE kind WHEN 'related' THEN 0 WHEN 'body' THEN 1 WHEN 'journal' THEN 2 ELSE 3 END, dst",
                (rel,),
            )
        ]
        backlinks = [
            {"src": r["src"], "kind": r["kind"], "anchor": r["anchor"], "context": r["context"],
             "summary": idx.get(r["src"], {}).get("summary", "")}
            for r in conn.execute(
                "SELECT src, kind, anchor, context FROM edges WHERE dst = ? ORDER BY CASE kind WHEN 'related' THEN 0 WHEN 'body' THEN 1 WHEN 'journal' THEN 2 ELSE 3 END, src",
                (rel,),
            )
        ]
    finally:
        conn.close()

    unlinked = []
    if include_unlinked:
        # Unlinked mentions targeting `rel`
        scan = scan_retroactive_links(brain, idx=idx, db_path=db_path)
        for src_rel, hits in sorted(scan["mentions"].items()):
            for h in hits:
                if h["dst"] == rel and not h["has_body"] and not h["has_related"]:
                    unlinked.append({"src": src_rel, "line": h["line"], "matched": h["matched"], "context": h["snippet"]})
        for j_rel, hits in sorted(scan["journal_paths"].items()):
            for h in hits:
                if h["dst"] == rel:
                    unlinked.append({"src": j_rel, "line": h["line"], "matched": h["raw"], "context": f"unlinked journal path ({h['label']})"})

    e = idx.get(rel, {})
    return {
        "page": {
            "rel": rel,
            "title": e.get("title", ""),
            "summary": e.get("summary", ""),
            "tags": e.get("tags", []),
            "verified": e.get("verified", ""),
            "valid_until": e.get("valid_until", ""),
            "sources": e.get("sources", []),
            "related": e.get("related", []),
        },
        "outlinks": outlinks,
        "backlinks": backlinks,
        "unlinked_mentions": unlinked,
    }


def extract_section_markdown(text, section_query):
    """Extract only the heading block matching `section_query` (plus YAML frontmatter header line if desired)."""
    if not section_query:
        return text
    target_slug = slugify_heading(section_query)
    masked = mask_all_code(text)
    matches = list(HEADING_RX.finditer(masked))
    for i, m in enumerate(matches):
        raw_line = text[m.start():m.end()]
        hm = HEADING_RX.match(raw_line)
        level = len(hm.group(1) if hm else m.group(1))
        htitle = (hm.group(2) if hm else m.group(2)).strip()
        if slugify_heading(htitle) == target_slug or htitle.lower() == section_query.lower():
            end_pos = len(text)
            for nxt in matches[i + 1:]:
                if len(nxt.group(1)) <= level:
                    end_pos = nxt.start()
                    break
            return text[m.start():end_pos].strip() + "\n"
    return text


def build_context_dossier(brain, target_query, hops=1, budget=24000, tag_vocab_map=None, idx=None, db_path=None):
    """Assemble a token-budgeted Markdown context dossier (`target` + backlinks + specificity-ranked neighbors)."""
    if idx is None:
        idx = sync_index(brain, db_path=db_path)
    budget = max(500, int(budget or 24000))
    hops = max(0, int(hops if hops is not None else 1))

    rel, sec, _cands = resolve_page_ref(brain, target_query, idx=idx, db_path=db_path)
    seed_rels = []
    if rel:
        seed_rels = [rel]
    else:
        words = [w for w in re.split(r"\s+", str(target_query or "").strip()) if w]
        ranked, _nb = search_pages(brain, words, idx=idx, tag_vocab_map=tag_vocab_map, limit=3, db_path=db_path)
        seed_rels = ranked
        sec = ""

    if not seed_rels:
        return f"# Context Dossier: {target_query}\n\n(No matching pages found in brain.)\n"

    chunks = [f"# Context Dossier: {target_query}\n"]
    used = len(chunks[0])

    def _append_within_budget(block):
        nonlocal used
        if used >= budget:
            return False
        rem = budget - used
        if len(block) <= rem:
            chunks.append(block)
            used += len(block)
            return True
        if rem > 160:
            cut = block[:rem - 60].rsplit("\n", 1)[0]
            tail = f"\n...[truncated at budget {budget} chars]\n"
            chunks.append(cut + tail)
            used += len(cut) + len(tail)
        return False

    # 1. Primary seed page(s)
    primary_cap = int(budget * (0.65 if hops > 0 else 0.92))
    for i, s_rel in enumerate(seed_rels):
        full = os.path.join(brain, s_rel)
        try:
            with open(full, encoding="utf-8", errors="replace") as fh:
                raw_txt = fh.read(MAX_PARSE_BYTES)
        except OSError:
            continue
        e = idx.get(s_rel, {})
        meta_bits = [f"path: `{s_rel}`"]
        if e.get("tags"):
            meta_bits.append(f"tags: `{', '.join(e['tags'])}`")
        if e.get("verified"):
            meta_bits.append(f"verified: `{e['verified']}`")
        if e.get("valid_until"):
            meta_bits.append(f"valid_until: `{e['valid_until']}`")
        body = extract_section_markdown(raw_txt, sec) if (i == 0 and sec) else raw_txt[frontmatter_end_offset(raw_txt):].strip()
        per_seed_cap = max(800, primary_cap // max(1, len(seed_rels)))
        if len(body) > per_seed_cap:
            body = body[:per_seed_cap].rsplit("\n", 1)[0] + "\n...[section excerpt]..."
        header = f"\n## Primary: {s_rel}" + (f"#{slugify_heading(sec)}" if (i == 0 and sec) else "") + "\n"
        header += " · ".join(meta_bits) + "\n"
        if e.get("summary"):
            header += f"> {e['summary']}\n"
        if not _append_within_budget(header + "\n" + body + "\n"):
            return "".join(chunks)

    # 2. Compact Backlinks overview for primary page (skip O(N) unlinked-mentions disk scan!)
    ginfo = inspect_page_graph(brain, seed_rels[0], idx=idx, db_path=db_path, include_unlinked=False)
    backlinks = [b for b in ginfo.get("backlinks", []) if b["kind"] != "tree"]
    if backlinks:
        bl_lines = ["\n## Backlinks\n"]
        for b in backlinks[:8]:
            anc = f"#{b['anchor']}" if b.get("anchor") else ""
            bl_lines.append(f"- `{b['src']}{anc}` ({b['kind']}): {b['context']}")
        _append_within_budget("\n".join(bl_lines) + "\n")

    # 3. Specificity-ranked multi-hop expansion
    frontier = list(seed_rels)
    visited = set(seed_rels)
    conn = open_graph_db(brain, db_path)
    try:
        for hop in range(1, hops + 1):
            if used >= budget - 200 or not frontier:
                break
            expanded = expand_1hop_neighbors(
                brain, frontier, skip_pages=visited, max_neighbors=5, include_daily_logs=False, db_path=db_path
            )
            if not expanded:
                break
            next_frontier = []
            for n_rel, sc, via_rel, kind in expanded:
                if used >= budget - 200:
                    break
                visited.add(n_rel)
                next_frontier.append(n_rel)
                # Check if there is a specific #anchor on the edge `via_rel -> n_rel`
                arow = conn.execute(
                    "SELECT anchor FROM edges WHERE src = ? AND dst = ? AND anchor != '' LIMIT 1",
                    (via_rel, n_rel),
                ).fetchone()
                target_anc = arow["anchor"] if arow else ""
                full_n = os.path.join(brain, n_rel)
                try:
                    with open(full_n, encoding="utf-8", errors="replace") as fh:
                        n_txt = fh.read(MAX_PARSE_BYTES)
                except OSError:
                    continue
                ne = idx.get(n_rel, {})
                n_body = extract_section_markdown(n_txt, target_anc) if target_anc else n_txt[frontmatter_end_offset(n_txt):].strip()
                if len(n_body) > 3000:
                    n_body = n_body[:3000].rsplit("\n", 1)[0] + "\n..."
                sec_hdr = (
                    f"\n## Neighbor ({hop}-hop, {kind} via `{via_rel}`, specificity {sc:.2f}): "
                    f"{n_rel}" + (f"#{target_anc}" if target_anc else "") + "\n"
                )
                if ne.get("summary"):
                    sec_hdr += f"> {ne['summary']}\n"
                if not _append_within_budget(sec_hdr + "\n" + n_body + "\n"):
                    break
            frontier = next_frontier
    finally:
        conn.close()

    return "".join(chunks)


# ---------------------------------------------------------------- Structured Conflict Queue (`_atlas/conflicts.json`)

def default_conflicts_path(brain):
    return os.path.join(brain, "_atlas", "conflicts.json")


def load_conflicts(brain, conflicts_path=None):
    path = conflicts_path or default_conflicts_path(brain)
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return list(data.get("items", []))
        if isinstance(data, list):
            return data
    except (OSError, ValueError):
        pass
    return []


def save_conflicts(brain, items, conflicts_path=None):
    path = conflicts_path or default_conflicts_path(brain)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    payload = {"version": 1, "items": items}
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def open_conflicts(brain, conflicts_path=None):
    return [c for c in load_conflicts(brain, conflicts_path) if c.get("status", "open") == "open"]


def add_conflict(brain, pages, summary, conflicts_path=None):
    items = load_conflicts(brain, conflicts_path)
    clean_pages = []
    for p in (pages or []):
        for part in str(p).split(","):
            s = fwd(part.strip())
            if s.startswith("brain/"):
                s = s[6:]
            if s and s not in clean_pages:
                clean_pages.append(s)
    summ = str(summary or "").strip()
    # Deduplicate identical open conflict
    for ex in items:
        if ex.get("status") == "open" and ex.get("summary", "").lower() == summ.lower() and sorted(ex.get("pages", [])) == sorted(clean_pages):
            return ex
    cid = "c-" + hashlib.sha1(f"{'|'.join(sorted(clean_pages))}|{summ}|{time.time_ns()}".encode("utf-8")).hexdigest()[:8]
    entry = {
        "id": cid,
        "status": "open",
        "pages": clean_pages,
        "summary": summ,
        "created": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
        "resolved": "",
        "resolution": "",
    }
    items.append(entry)
    save_conflicts(brain, items, conflicts_path)
    return entry


def resolve_conflict(brain, conflict_id, resolution="", conflicts_path=None):
    items = load_conflicts(brain, conflicts_path)
    cid = str(conflict_id or "").strip()
    matched = None
    for it in items:
        if it.get("id") == cid or (cid and it.get("id", "").startswith(cid) and it.get("status") == "open"):
            it["status"] = "resolved"
            it["resolved"] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
            if resolution:
                it["resolution"] = str(resolution).strip()
            matched = it
            break
    if matched is not None:
        save_conflicts(brain, items, conflicts_path)
    return matched


_GENERIC_STEM_HEADS = {
    "allgemein", "alltag", "analyse", "archiv", "archive", "area", "bereich", "business", "businessplan",
    "checkliste", "coaching", "custom", "datums", "der", "die", "das", "dokumente", "dossier", "entscheidungsanalyse",
    "experimente", "files", "financial", "finanzen", "fuhrpark", "funktionsspezifikation", "gaming", "gemeinsam",
    "geometrie", "gesundheit", "gruendungsleitfaden", "guide", "hausrat", "howto", "hund", "ideale", "ideen",
    "index", "insights", "karriere", "kognitive", "konten", "laufende", "laufwerke", "leitfaden", "leistungsnachweis",
    "master", "masterplan", "mentale", "mental", "misc", "model", "modelle", "muster", "notes", "offene",
    "optimierung", "overview", "people", "peripherie", "person", "persoenlicher", "philosophie", "physiologie",
    "plan", "planung", "playbook", "privat", "project", "projects", "projekt", "projekte", "protokoll",
    "psychometrie", "psychometrisches", "radsport", "readme", "rechnungsaufstellung", "referenzen", "regeln",
    "reibung", "report", "roadmap", "router", "settings", "simulation", "sonstiges", "spiele", "steuern",
    "strategische", "system", "tagesrhythmus", "technik", "template", "training", "uebersicht", "umfassende",
    "unterlagen", "unternehmertum", "vergleich", "versicherungen", "vertraege", "vorlage", "werte", "wissen",
    "wissensdatenbank", "wohnen", "wohnung", "zeitformate", "ziele",
}


def build_entity_vocab(idx, skip_pages):
    """Build deterministic entity lead vocabulary `{term: rel}` from index metadata."""
    terms = {}
    derived = {}  # norm_term -> list of (rel, raw_term)

    def _add_derived(raw_t, dst_rel):
        cleaned = re.sub(r"\s+", " ", str(raw_t or "")).strip(" -–—:·,;/|")
        nl = norm_text(cleaned).strip()
        if not nl or len(nl) < 4 or len(nl) > 60:
            return
        if nl in PROMPT_STOPWORDS or nl in _GENERIC_STEM_HEADS:
            return
        if re.match(r"^(?:\d+|\d{4}-\d{2}-\d{2})$", nl):
            return
        derived.setdefault(nl, []).append((dst_rel, cleaned))

    for rel, e in idx.items():
        if rel in skip_pages or not is_user_knowledge_rel(rel):
            continue
        if "/files/" in rel:
            continue
        title = e.get("title", "")
        is_hub = rel.endswith("README.md") and not (rel.startswith("projects/") and rel.count("/") == 2)
        if 3 <= len(title) <= 70 and not is_hub:
            terms.setdefault(title, rel)
        if not is_hub:
            base_title = re.sub(r"^[^\wA-Za-zÄÖÜäöüß]+", "", title)
            base_title = re.sub(r"(?i)^(?:project|projekt|person|area|bereich)\s*:\s*", "", base_title).strip()
            base_title = re.split(r"\s+[—–]\s+|\s+-\s+(?=[A-ZÄÖÜ])", base_title)[0]
            base_title = re.sub(r"\s*\([^)]*\)\s*", " ", base_title)
            base_title = re.sub(r"\s+", " ", base_title).strip()
            if 4 <= len(base_title) <= 60 and base_title != title:
                _add_derived(base_title, rel)
            org_base = re.sub(r"(?i)\s+(?:e\.?\s*v\.?|gmbh|gbr|ag|ug|se|kg|inc\.?|llc)$", "", base_title).strip()
            if 4 <= len(org_base) <= 50 and org_base != base_title:
                _add_derived(org_base, rel)
            for part in re.split(r"\s*(?::|&|\+|/|·)\s*", base_title):
                part = part.strip()
                p_words = [norm_text(w) for w in re.findall(r"[\w.-]+", part)]
                if part and not all(w in _GENERIC_STEM_HEADS or w in PROMPT_STOPWORDS for w in p_words):
                    _add_derived(part, rel)
            raw_stem = os.path.splitext(os.path.basename(rel))[0]
            stem = raw_stem.replace("-", " ").replace("_", " ").strip()
            if 4 <= len(stem) <= 60 and stem.lower() not in ("index", "readme") and not re.match(r"^\d{4}", stem):
                terms.setdefault(stem, rel)
                for chunk in re.split(r"\s+(?:und|and|vs|oder|mit)\s+", stem, flags=re.IGNORECASE):
                    c_words = [norm_text(w) for w in chunk.split() if w]
                    if c_words and not all(w in _GENERIC_STEM_HEADS or w in PROMPT_STOPWORDS for w in c_words):
                        _add_derived(chunk, rel)
                s_words = stem.split()
                if len(s_words) >= 3 and norm_text(s_words[0]) not in _GENERIC_STEM_HEADS and norm_text(s_words[0]) not in PROMPT_STOPWORDS:
                    if norm_text(s_words[1]) not in ("und", "and", "mit", "fuer", "fur", "von", "im", "in"):
                        _add_derived(f"{s_words[0]} {s_words[1]}", rel)
                for sw in s_words:
                    nsw = norm_text(sw)
                    if len(nsw) >= 6 and nsw.isalpha() and nsw not in _GENERIC_STEM_HEADS and nsw not in PROMPT_STOPWORDS:
                        _add_derived(sw, rel)
        if rel.startswith("people/") and title:
            words = title.split()
            if len(words) >= 2 and len(words[-1]) >= 4:
                terms.setdefault(words[-1], rel)
            if words and len(words[0]) >= 3:
                terms.setdefault(words[0], rel)
        for a in e.get("aliases", []):
            terms.setdefault(a, rel)

    existing_norm = {norm_text(k).strip() for k in terms}
    for nl, entries in derived.items():
        if nl in existing_norm:
            continue
        rels = sorted({r for r, _raw in entries}, key=lambda r: (len(r), r))
        parents = {os.path.dirname(r) for r in rels}
        if len(rels) == 1 or len(parents) == 1:
            chosen_rel = rels[0]
            disp = next(raw for r, raw in entries if r == chosen_rel)
            terms.setdefault(disp, chosen_rel)
            existing_norm.add(nl)
    for t in idx.get("glossary.md", {}).get("glossary", []):
        if norm_text(t).strip() not in existing_norm:
            terms.setdefault(t, "glossary.md")
    return terms


def auto_heal_dirty_pages(brain, dirty_rels, tag_vocab_map=None, db_path=None):
    """Filter dirty relative paths to user Markdown pages and run `auto_heal_pages`."""
    clean = [
        p for p in (dirty_rels or [])
        if p and p.lower().endswith(".md") and not p.startswith(("_atlas/", "_secrets/", "_archive/"))
    ]
    if not clean:
        return 0
    return auto_heal_pages(brain, clean, tag_vocab_map=tag_vocab_map, db_path=db_path)


# ---------------------------------------------------------------- brain metadata, routing & calendar queries

_NAME_STOP = {"test", "tests", "app", "apps", "demo", "tmp", "temp", "notes", "misc", "code", "project", "projekt",
              "projects", "projekte", "readme", "main", "src", "docs", "data", "web", "api", "tool", "tools"}
_CAL_STOP = {"und", "oder", "fuer", "für", "der", "die", "das", "mit", "bei", "von", "auf", "des", "dem", "den",
             "ein", "eine", "monat", "monats", "jahr", "tag", "tage", "ab", "bis", "inkl", "bzw", "sowie", "pro",
             "uhr", "euro", "soll", "eingang"}
_DATE_ITEM_RX = re.compile(
    r"^\s*(?:-\s*)?(\[[ xX-]\]\s*)?(?:yearly\s+|--)?(\d{4}-\d{2}-\d{2}|\d{2}-\d{2})"
    r"(?:\.\.(\d{4}-\d{2}-\d{2}))?\b\s*[-:–—]?\s*(.*)$", re.I
)
_TODO_ITEM_RX = re.compile(r"^\s*-\s*\[([ xX-])\]\s*(?:\[(high|med|low)\]\s*)?(.+)$", re.I)


def norm_path(p):
    p = os.path.normpath(os.path.expanduser(str(p).strip().strip("\"'")))
    return p.replace("\\", "/").lower() if os.name == "nt" else p


def resolve_project_path(path, root):
    p = os.path.expanduser(str(path).strip())
    return os.path.normpath(p if os.path.isabs(p) or re.match(r"^[A-Za-z]:", p) else os.path.join(root, p))


def load_tag_vocab(brain):
    """brain/tags.md: {tag: [synonyms]} from rows `| **tag** | meaning | syn1, syn2 |`."""
    vocab = {}
    try:
        with open(os.path.join(brain, "tags.md"), encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return vocab
    for line in text.splitlines():
        if not line.startswith("|") or line.count("|") < 3:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        m = re.match(r"^\*\*([^*]+)\*\*$", cells[0])
        if m:
            syn = cells[2] if len(cells) > 2 else ""
            vocab[m.group(1).strip().lower()] = [s.strip().lower() for s in syn.split(",") if s.strip()]
    return vocab


def list_projects(idx, root):
    """Registry: one entry per project page (projects/<slug>/README.md or projects/<slug>.md)."""
    out = []
    for rel, e in idx.items():
        parts = rel.split("/")
        if parts[0] != "projects" or rel == "projects/README.md":
            continue
        if len(parts) == 3 and parts[2].lower() == "readme.md":
            slug = parts[1]
        elif len(parts) == 2:
            slug = os.path.splitext(parts[1])[0]
        else:
            continue
        title = re.sub(r"(?i)^(project|projekt)\s*:\s*", "", e.get("title", "")).strip()
        names = {slug, title, *e.get("aliases", [])}
        names |= {os.path.basename(os.path.normpath(p)) for p in e.get("paths", [])}
        out.append({"slug": slug, "page": rel, "title": title or slug, "paths": e.get("paths", []),
                    "resolved": [resolve_project_path(p, root) for p in e.get("paths", [])],
                    "summary": e.get("summary", ""), "names": sorted(n for n in names if n),
                    "status": e.get("status", "")})
    return out


def _project_name_rx(name):
    tokens = [t for t in re.split(r"[\s_\-./]+", norm_text(name)) if t]
    if not tokens or (len(tokens) == 1 and (len(tokens[0]) < 4 or tokens[0] in _NAME_STOP)):
        return None
    return re.compile(r"(?<![a-z0-9])" + r"[\s_\-./]*".join(map(re.escape, tokens)) + r"(?![a-z0-9])")


def route_projects(prompt, cwd, idx, root, max_routes=3):
    """Projects the message or the working folder points to: [(project, reason)]."""
    found = {}
    here = norm_path(cwd) if cwd else ""
    text = norm_text(prompt)
    for p in list_projects(idx, root):
        inactive = str(p.get("status") or "").strip().lower() in ("done", "archived")
        for full in p["resolved"]:
            r = norm_path(full).rstrip("/")
            if here and (here == r or here.startswith(r + "/")):
                found.setdefault(p["slug"], (p, "chat runs in its folder"))
            if r and r in text:
                found.setdefault(p["slug"], (p, "path in message"))
        cand_names = [p["slug"]] if inactive else p["names"]
        for name in cand_names:
            rx = _project_name_rx(name)
            if rx and rx.search(text):
                found.setdefault(p["slug"], (p, f"'{name}' in message"))
                break
    return list(found.values())[:max_routes]


def detect_user_extensions(brain, prompt):
    """Match user-grown custom skills/commands in `brain/skills/*/SKILL.md` (`triggers:` or `aliases:`)."""
    skills_dir = os.path.join(brain, "skills")
    if not os.path.isdir(skills_dir) or not str(prompt or "").strip():
        return []
    low = norm_text(prompt)
    core_skills_dir = os.path.join(brain, "_atlas", "skills")
    core_names = set(os.listdir(core_skills_dir)) if os.path.isdir(core_skills_dir) else set()
    hits = []
    for name in sorted(os.listdir(skills_dir)):
        sk_md = os.path.join(skills_dir, name, "SKILL.md")
        if not os.path.isfile(sk_md):
            continue
        try:
            with open(sk_md, encoding="utf-8", errors="replace") as fh:
                fm = parse_frontmatter(fh.read(4000))
        except OSError:
            continue
        trigs = list(as_list(fm.get("triggers"))) + list(as_list(fm.get("aliases")))
        if name not in core_names and len(name) >= 4:
            trigs.append(name)
            trigs.append(name.replace("-", " "))
        for tr in trigs:
            tn = norm_text(tr).strip()
            if len(tn) >= 4 and re.search(r"(?<![\w-])" + re.escape(tn) + r"(?![\w-])", low):
                cmd_cand = ""
                for sp in (
                    os.path.join(brain, "howto", "scripts", f"{name}.py"),
                    os.path.join(skills_dir, name, "scripts", f"{name}.py"),
                ):
                    if os.path.isfile(sp):
                        cmd_cand = name
                        break
                hits.append((name, f"skills/{name}/SKILL.md", cmd_cand))
                break
    return hits


def cal_tokens(text):
    words = re.findall(r"[a-z0-9äöüß]{3,}", str(text or "").lower())
    return {w for w in words if w not in _CAL_STOP}


def clean_md_inline(text):
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", str(text or ""))
    text = text.replace("**", "").replace("`", "").strip()
    return re.sub(r"\s*:\s*$", "", text).strip()


def _is_dup_cal_item(candidate, existing_items):
    c_start, c_end = candidate["start"], candidate["end"]
    c_what = candidate["what"].lower().strip()
    c_tokens = cal_tokens(c_what)
    c_rel = candidate["rel"]
    c_in_cal = c_rel.startswith("calendar/")
    c_area = c_rel.split("/")[:2]
    for ex in existing_items:
        if ex["start"] != c_start or ex["end"] != c_end:
            continue
        if c_in_cal and ex["rel"].startswith("calendar/"):
            if (
                ex["what"].lower().strip() == c_what
                and ex.get("time", "") == candidate.get("time", "")
                and ex.get("kind", "") == candidate.get("kind", "")
            ):
                return True
            continue
        if ex["what"].lower().strip() == c_what:
            return True
        if ex["rel"] == c_rel:
            continue
        ex_tokens = cal_tokens(ex["what"])
        if not c_tokens or not ex_tokens:
            continue
        overlap = len(c_tokens & ex_tokens)
        min_len = max(min(len(c_tokens), len(ex_tokens)), 1)
        same_area = (ex["rel"].split("/")[:2] == c_area) or ex["rel"].startswith("calendar/")
        if (same_area and overlap >= 2 and overlap / min_len >= 0.5) or (overlap >= 3 and overlap / min_len >= 0.5):
            return True
    return False


def collect_calendar_items(brain, idx, parse_line_fn, days=30, past_days=3650, include_done=False):
    today = dt.date.today()
    items = []
    cal_dir = os.path.join(brain, "calendar")
    if os.path.isdir(cal_dir):
        for fn in sorted(os.listdir(cal_dir)):
            if not fn.lower().endswith(".md"):
                continue
            rel = f"calendar/{fn}"
            try:
                with open(os.path.join(cal_dir, fn), encoding="utf-8", errors="replace") as fh:
                    lines = fh.read().splitlines()
            except OSError:
                continue
            in_fm = False
            in_fence = False
            fm_layer = os.path.splitext(fn)[0].lower()
            fm_label = "Personal" if fn.lower() == "readme.md" else os.path.splitext(fn)[0]
            fm_color = ""
            fm_mode = "bidirectional"
            for i, line in enumerate(lines):
                if i == 0 and line.strip() == "---":
                    in_fm = True
                    continue
                if in_fm:
                    st_l = line.strip()
                    if st_l in ("---", "..."):
                        in_fm = False
                    elif ":" in st_l:
                        fk, fv = st_l.split(":", 1)
                        fk = fk.strip().lower()
                        fv = fv.strip().strip("\"'")
                        if fk == "cal_layer" and fv:
                            fm_layer = fv.lower()
                        elif fk == "cal_label" and fv:
                            fm_label = fv
                        elif fk == "cal_color" and fv:
                            fm_color = fv
                        elif fk == "cal_mode" and fv:
                            fm_mode = fv.lower()
                    continue
                if re.match(r"^\s*(`{3,}|~{3,})", line):
                    in_fence = not in_fence
                    continue
                if in_fence:
                    continue
                item = parse_line_fn(line, rel, today, default_kind="event")
                if not item:
                    continue
                item["line"] = i + 1
                item["layer"] = fm_layer
                item["layer_label"] = fm_label
                if fm_color:
                    item["layer_color"] = fm_color
                item["layer_mode"] = fm_mode
                item["can_toggle"] = (fm_mode != "read-only") and bool(re.match(r"^\s*(?:[-*+]|\d+\.)?\s*\[[ xX-]\]\s+", line))
                if not include_done and item["status"] != "open":
                    continue
                if -past_days <= item["delta"] <= days and not _is_dup_cal_item(item, items):
                    items.append(item)
    ordered_idx = sorted(
        idx.items(),
        key=lambda kv: (1 if kv[0].endswith("/README.md") and not kv[0].startswith("self/") else 0, kv[0]),
    )
    for rel, e in ordered_idx:
        for raw in e.get("due", []):
            item = parse_line_fn(raw, rel, today, default_kind="deadline")
            if not item:
                continue
            item["line"] = 0
            item["can_toggle"] = (item["kind"] in ("todo", "deadline") and not item.get("yearly"))
            if not include_done and item["status"] != "open":
                continue
            if -past_days <= item["delta"] <= days and not _is_dup_cal_item(item, items):
                items.append(item)
    return sorted(items, key=lambda x: (x["delta"], x["start"], x["time"], x["what"]))


def collect_open_todos(brain, strip_sync_fn, include_done=False):
    out = []
    prio_rank = {"high": 0, "med": 1, "low": 2}

    def _add_todo(status, prio, what, rel, line_no=0, can_toggle=False):
        what_clean = clean_md_inline(what)
        if len(what_clean) < 4:
            return
        t_new = cal_tokens(what_clean)
        for ex in out:
            if ex["what"].lower() == what_clean.lower():
                return
            if rel == "calendar/README.md" and ex["rel"] == "calendar/README.md":
                continue
            t_ex = cal_tokens(ex["what"])
            if t_new and t_ex:
                overlap = len(t_new & t_ex)
                if overlap >= 2 and overlap / max(min(len(t_new), len(t_ex)), 1) >= 0.6:
                    return
        out.append({
            "status": status, "prio": prio, "what": what_clean, "rel": rel,
            "line": line_no, "can_toggle": can_toggle, "_r": prio_rank.get(prio, 1),
        })

    cal_dated_entries = []
    cal_readme = os.path.join(brain, "calendar", "README.md")
    if os.path.isfile(cal_readme):
        try:
            with open(cal_readme, encoding="utf-8", errors="replace") as fh:
                lines = fh.read().splitlines()
        except OSError:
            lines = []
        in_todos = False
        in_fence = False
        for idx_ln, line in enumerate(lines, 1):
            if re.match(r"^\s*(`{3,}|~{3,})", line):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            if line.startswith("## "):
                in_todos = any(w in line.lower() for w in ("to-do", "todo", "aufgaben", "backlog"))
                continue
            dm = _DATE_ITEM_RX.match(line)
            if dm:
                d_box = (dm.group(1) or "").strip().lower()
                if d_box != "[-]":
                    rest_d, _uid = strip_sync_fn(dm.group(4))
                    rest_d = re.sub(r"^\d{1,2}:\d{2}(?:-\d{1,2}:\d{2})?\s+", "", rest_d.strip())
                    rest_d = re.sub(r"^\[[a-zA-Z0-9_:-]+\]\s*", "", rest_d).strip()
                    d_clean = clean_md_inline(rest_d)
                    if len(d_clean) >= 4:
                        cal_dated_entries.append((d_clean.lower(), cal_tokens(d_clean)))
                continue
            m = _TODO_ITEM_RX.match(line)
            if not m:
                continue
            if not in_todos and not m.group(2):
                continue
            box = m.group(1).lower()
            status = "done" if box == "x" else ("skipped" if box == "-" else "open")
            if not include_done and status != "open":
                continue
            prio = (m.group(2) or "med").lower()
            _add_todo(status, prio, m.group(3).strip(), "calendar/README.md", line_no=idx_ln, can_toggle=True)

    def _already_dated_in_calendar(what_text):
        wc = clean_md_inline(what_text).lower()
        t_c = cal_tokens(wc)
        for d_low, t_d in cal_dated_entries:
            if wc == d_low or (len(wc) >= 10 and (wc in d_low or d_low in wc)):
                return True
            if t_c and t_d:
                ov = len(t_c & t_d)
                if ov >= 2 and ov / max(min(len(t_c), len(t_d)), 1) >= 0.6:
                    return True
        return False

    for sub in ("areas", "projects", "self"):
        sdir = os.path.join(brain, sub)
        if not os.path.isdir(sdir):
            continue
        for dp, dns, fns in os.walk(sdir):
            dns[:] = sorted(d for d in dns if not d.startswith(".") and d not in SKIP_DIRS)
            for fn in sorted(fns):
                if not fn.lower().endswith(".md"):
                    continue
                full = os.path.join(dp, fn)
                rel = os.path.relpath(full, brain).replace("\\", "/")
                is_checklist_file = any(w in fn.lower() for w in ("todo", "checkliste", "aufgaben"))
                try:
                    with open(full, encoding="utf-8", errors="replace") as fh:
                        lines = fh.read(262_144).splitlines()
                except OSError:
                    continue
                in_open_sec = False
                in_fence = False
                for idx_ln, line in enumerate(lines, 1):
                    if re.match(r"^\s*(`{3,}|~{3,})", line):
                        in_fence = not in_fence
                        continue
                    if in_fence:
                        continue
                    if line.startswith("#"):
                        low_h = line.lower()
                        in_open_sec = any(w in low_h for w in ("offene punkte", "offene to-dos", "open to-dos",
                                                               "noch offen", "checkliste", "backlog"))
                        if "erledigt" in low_h and "offen" not in low_h:
                            in_open_sec = False
                        continue
                    if _DATE_ITEM_RX.match(line):
                        continue
                    tm = _TODO_ITEM_RX.match(line)
                    if tm:
                        box = tm.group(1).lower()
                        status = "done" if box == "x" else ("skipped" if box == "-" else "open")
                        if not include_done and status != "open":
                            continue
                        raw_w = tm.group(3).strip()
                        if raw_w.startswith("(") or len(raw_w) < 4:
                            continue
                        if _already_dated_in_calendar(raw_w):
                            continue
                        _add_todo(status, (tm.group(2) or "med").lower(), raw_w, rel, line_no=idx_ln, can_toggle=True)
                        continue
                    if is_checklist_file and in_open_sec:
                        nm = re.match(r"^\d+\.\s+\*\*(.+?)\*\*(.*)$", line.strip())
                        if nm:
                            headline = (nm.group(1) + " " + nm.group(2)).strip()
                            if re.search(r"\b(erledigt|abgeschlossen|done)\b", headline, re.I):
                                continue
                            if _already_dated_in_calendar(headline):
                                continue
                            prio = "high" if re.search(r"\b(urgent|dringend|nachziehen|nachtragen|frist|deadline)\b", headline, re.I) else "med"
                            _add_todo("open", prio, headline, rel, line_no=idx_ln, can_toggle=False)
    return sorted(out, key=lambda x: (x["_r"], x["what"]))


def collect_actionable_tasks(cal_items, open_todos_list):
    """Priority-ordered actionable tasks with stable #1..#k numbering (`urgent_dated -> undated -> upcoming_dated`)."""
    urgent_dated, upcoming_dated = [], []
    for it in cal_items:
        if it["kind"] not in ("todo", "deadline"):
            continue
        delta = it["delta"]
        overdue_d = -delta if delta < 0 else 0
        is_stale = bool(overdue_d >= 7 and it["kind"] == "todo")
        if delta < 0:
            if it["kind"] == "deadline":
                prio, badge = "overdue", f"DEADLINE OVERDUE +{overdue_d} d · {it['start'].isoformat()}"
            elif is_stale:
                prio, badge = "overdue", f"STALE +{overdue_d} d · {it['start'].isoformat()}"
            else:
                prio, badge = "overdue", f"OVERDUE +{overdue_d} d · {it['start'].isoformat()}"
        elif delta == 0:
            prio, badge = "today", f"DUE TODAY · {it['start'].isoformat()}"
        else:
            prio, badge = "scheduled", f"in {delta} d · {it['start'].isoformat()}"
        item = {
            "source": "due_fm" if int(it.get("line") or 0) == 0 else "dated",
            "kind": it["kind"], "prio": prio, "badge": badge, "date": it["start"].isoformat(),
            "delta": delta, "overdue_days": overdue_d, "stale": is_stale,
            "what": clean_md_inline(it["what"]), "rel": it["rel"],
            "line": int(it.get("line") or 0), "can_toggle": bool(it.get("can_toggle", False)),
        }
        (urgent_dated if delta <= 0 else upcoming_dated).append(item)

    all_dated = urgent_dated + upcoming_dated
    undated = []
    for td in open_todos_list:
        w_clean = td["what"]
        t_new = cal_tokens(w_clean)
        dup = False
        for ex in all_dated:
            if ex["what"].lower() == w_clean.lower():
                dup = True
                break
            t_ex = cal_tokens(ex["what"])
            if t_new and t_ex:
                overlap = len(t_new & t_ex)
                if td["rel"] == "calendar/README.md" and ex["rel"] == "calendar/README.md":
                    if overlap >= 3 and overlap / max(len(t_new), len(t_ex), 1) >= 0.85:
                        dup = True
                        break
                elif overlap >= 2 and overlap / max(min(len(t_new), len(t_ex)), 1) >= 0.6:
                    dup = True
                    break
        if dup:
            continue
        undated.append({
            "source": "undated", "kind": "todo", "prio": td["prio"], "badge": f"OPEN · {td['prio']}",
            "date": "", "delta": None, "what": w_clean, "rel": td["rel"],
            "line": int(td.get("line") or 0), "can_toggle": bool(td.get("can_toggle", False)),
        })

    out = urgent_dated + undated + upcoming_dated
    for i, item in enumerate(out, 1):
        item["num"] = i
    return out



