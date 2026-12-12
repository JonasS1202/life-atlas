"""Central YAML frontmatter parser & safe serializer for Atlas (Python 3 stdlib only).

Shared single source of truth across `atlas.py` (`cli_*`), `graph_engine.py`, and `atlas_hook.py`.
Handles inline `#` comments outside quotes, escaped quotes, `end > 0` delimiter guard,
inline `[a, b]` lists, block `- item` lists, multiline YAML `>`/`|` scalars, and scoped tag normalization.
"""
import json
import re


def strip_yaml_comment(val):
    """Strip an unquoted YAML `# ...` comment (only at start or after whitespace outside quotes)."""
    s = str(val or "")
    in_quote = None
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if in_quote:
            if ch == "\\" and in_quote == '"' and i + 1 < n:
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
        else:
            if ch in ('"', "'"):
                in_quote = ch
            elif ch == "#" and (i == 0 or s[i - 1].isspace()):
                return s[:i].rstrip()
        i += 1
    return s.strip()


def unquote_yaml_scalar(val):
    """Unquote a single- or double-quoted YAML scalar (preserving escaped characters)."""
    s = str(val or "").strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        return inner.replace('\\"', '"').replace("\\n", "\n").replace("\\t", "\t").replace("\\\\", "\\")
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


def yaml_quote_scalar(val):
    """Quote a YAML scalar safely with JSON double-quotes when it contains YAML syntax characters."""
    s = str(val or "").replace("\r", " ").replace("\n", " ").strip()
    if not s:
        return '""'
    if (
        any(ch in s for ch in (":", "#", '"', "'", "[", "]", "{", "}", ","))
        or s[0] in ("-", "?", "!", "*", "&", "@", "`", "|", ">", "%")
        or s.lower() in ("true", "false", "null", "yes", "no", "on", "off")
    ):
        return json.dumps(s, ensure_ascii=False)
    return s


def _find_frontmatter_close(text):
    """Return index of `\\n---` closing YAML frontmatter on its own line (allowing trailing spaces/tabs), or -1."""
    if not (text and (text.startswith("---\n") or text.startswith("---\r\n"))):
        return -1
    pos = 3
    n = len(text)
    while True:
        cand = text.find("\n---", pos)
        if cand <= 0:
            return -1
        after = cand + 4
        while after < n and text[after] in (" ", "\t"):
            after += 1
        if after == n or text[after] in ("\r", "\n"):
            return cand
        pos = cand + 4


def frontmatter_end_offset(text):
    """Return character offset right after closing `---` line of YAML frontmatter, or 0 if none."""
    end = _find_frontmatter_close(text)
    if end <= 0:
        return 0
    after = end + 4
    n = len(text)
    while after < n and text[after] in (" ", "\t"):
        after += 1
    if after < n and text[after] == "\r":
        after += 1
    if after < n and text[after] == "\n":
        after += 1
    elif after < n:
        return 0
    return after


def _split_yaml_inline_list(inner):
    """Split a YAML inline list body on unquoted commas (preserves commas inside single/double quotes)."""
    items = []
    cur = []
    quote = None
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < n:
                cur.append(ch)
                cur.append(inner[i + 1])
                i += 2
                continue
            if quote == "'" and ch == "'" and i + 1 < n and inner[i + 1] == "'":
                cur.append("''")
                i += 2
                continue
            cur.append(ch)
            if ch == quote:
                quote = None
            i += 1
        elif ch in ('"', "'"):
            quote = ch
            cur.append(ch)
            i += 1
        elif ch == ",":
            tok = "".join(cur).strip()
            if tok:
                items.append(unquote_yaml_scalar(tok))
            cur = []
            i += 1
        else:
            cur.append(ch)
            i += 1
    tok = "".join(cur).strip()
    if tok:
        items.append(unquote_yaml_scalar(tok))
    return items


def parse_frontmatter(text):
    """Small YAML subset parser supporting inline/block lists, `#` inside quotes, escapes, and `>`/`|` block scalars."""
    end = _find_frontmatter_close(text)
    if end <= 0:
        return {}
    out, key = {}, None
    lines = text[3:end].splitlines()
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        m = re.match(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$", line)
        if m and not line.startswith((" ", "\t", "-")):
            key = m.group(1).lower()
            raw_v = m.group(2).strip()
            if raw_v in (">", ">-", ">+", "|", "|-", "|+"):
                block_lines = []
                i += 1
                while i < n and (not lines[i].strip() or lines[i].startswith((" ", "\t"))):
                    block_lines.append(lines[i].strip() if lines[i].strip() else "")
                    i += 1
                while block_lines and not block_lines[-1]:
                    block_lines.pop()
                if raw_v.startswith("|"):
                    out[key] = "\n".join(block_lines)
                else:
                    out[key] = " ".join(ln for ln in block_lines if ln)
                continue
            val = strip_yaml_comment(raw_v).strip()
            if val.startswith("[") and val.endswith("]"):
                out[key] = _split_yaml_inline_list(val[1:-1])
            else:
                out[key] = unquote_yaml_scalar(val) if val else []
            i += 1
            continue
        m = re.match(r"^\s*-\s+(.*)$", line)
        if m and key is not None:
            if not isinstance(out.get(key), list):
                out[key] = [out[key]] if out.get(key) else []
            out[key].append(unquote_yaml_scalar(strip_yaml_comment(m.group(1)).strip()))
        i += 1
    return out


def normalize_frontmatter_tags(text, syn_map):
    """Replace tag synonyms ONLY inside the YAML frontmatter `tags:` field (inline or block list), deduplicating."""
    fm_end = frontmatter_end_offset(text)
    if fm_end <= 0 or not syn_map:
        return text, []
    norm_syn = {str(k).strip().lower(): str(v).strip().lower() for k, v in syn_map.items() if k and v}
    fm_raw = text[:fm_end]
    body = text[fm_end:]
    lines = fm_raw.splitlines(keepends=True)
    changed = []
    out_lines = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        m = re.match(r"^([ \t]*tags[ \t]*:[ \t]*)(.*)$", ln, re.IGNORECASE)
        if not m or ln.startswith((" ", "\t")):
            out_lines.append(ln)
            i += 1
            continue
        prefix = m.group(1)
        rest_full = m.group(2)
        eol = "\r\n" if ln.endswith("\r\n") else ("\n" if ln.endswith("\n") else "")
        rest = rest_full.rstrip("\r\n")
        val_clean = strip_yaml_comment(rest)
        if val_clean.startswith("[") and val_clean.endswith("]"):
            items = [v.strip().strip("\"'") for v in val_clean[1:-1].split(",") if v.strip()]
            new_items, seen = [], set()
            for item in items:
                low = item.lower()
                repl = norm_syn.get(low, item)
                if repl.lower() != low:
                    changed.append((item, repl))
                if repl.lower() not in seen:
                    seen.add(repl.lower())
                    new_items.append(repl)
            out_lines.append(f"{prefix}[{', '.join(new_items)}]{eol}")
            i += 1
            continue
        if not val_clean:
            out_lines.append(ln)
            i += 1
            seen = set()
            while i < len(lines):
                bln = lines[i]
                bm = re.match(r"^([ \t]+-[ \t]+)(.+?)(\r?\n?)$", bln)
                if not bm:
                    break
                b_pre, b_raw, b_eol = bm.group(1), bm.group(2), bm.group(3)
                b_item = strip_yaml_comment(b_raw).strip().strip("\"'")
                low = b_item.lower()
                repl = norm_syn.get(low, b_item)
                if repl.lower() != low:
                    changed.append((b_item, repl))
                if repl.lower() not in seen:
                    seen.add(repl.lower())
                    out_lines.append(f"{b_pre}{repl}{b_eol}")
                i += 1
            continue
        item = val_clean.strip("\"'")
        low = item.lower()
        repl = norm_syn.get(low, item)
        if repl.lower() != low:
            changed.append((item, repl))
        out_lines.append(f"{prefix}{repl}{eol}")
        i += 1
    if not changed:
        return text, []
    return "".join(out_lines) + body, changed
