#!/usr/bin/env python3
"""
Atlas Multi-Account IMAP Engine (atlas_mail.py).
Reads credentials strictly from <ROOT>/brain/_secrets/mail.env.

Architecture & Safety Principles:
1. All read/inspection commands (accounts, folders, list, read, search, audit, and
   inspect-only flags/labels) strictly select mailboxes with readonly=True and fetch
   bodies via BODY.PEEK[], so read/unread states (\\Seen) are NEVER mutated accidentally.
2. Write commands (move, copy, trash, delete, flags, labels, mkdir) enforce a multi-stage
   Safety Gate:
   - Stage 1: Account Write-Guard (checks MAIL_<ID>_ALLOW_WRITE in mail.env; default allowed
     unless explicitly set to false/0).
   - Stage 2: Pre-Flight Preview (fetches affected UIDs in readonly=True first and prints
     exact Subject, From, Date, current FLAGS/LABELS, and target_folder / planned action).
   - Stage 3: Execution Gate (--dry-run stops after preview; without --yes / -y, interactive
     TTY prompts for confirmation, and non-interactive agent calls abort with instructions
     to ask the user first).
3. Standards Compliance:
   - RFC 3501 (IMAP4rev1: FLAGS, COPY, STORE, EXPUNGE, Modified UTF-7 folder names)
   - RFC 4315 (IMAP UIDPLUS: UID EXPUNGE for surgical single-UID expunging)
   - RFC 6154 (IMAP LIST Extension for Special-Use Mailboxes: \\Trash, \\Sent, \\All, \\Archive)
   - RFC 6851 (IMAP MOVE Extension: atomic UID MOVE with safe COPY + STORE + EXPUNGE fallback)
   - Gmail IMAP Extensions (X-GM-EXT-1: X-GM-LABELS management)
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import email
import email.header
import email.message
import email.utils
from html.parser import HTMLParser
import imaplib
import json
import os
from pathlib import Path
import re
import shlex
import ssl
import stat
import sys
from typing import Any

sys.dont_write_bytecode = True


def resolve_default_secrets_path(explicit_root: str | None = None, explicit_env: str | None = None) -> Path:
    """Dynamically locate <ROOT>/brain/_secrets/mail.env across any OS or installation path."""
    if explicit_env:
        return Path(explicit_env).expanduser().resolve()
    root_env = explicit_root or os.environ.get("ATLAS_ROOT")
    if root_env:
        root_path = Path(root_env).expanduser().resolve()
        if (root_path / "_secrets").is_dir() or root_path.name == "brain":
            return root_path / "_secrets" / "mail.env"
        return root_path / "brain" / "_secrets" / "mail.env"

    here = Path(__file__).resolve()
    for parent in here.parents:
        if parent.name == "brain" and ((parent / "_atlas").exists() or (parent / "INDEX.md").exists()):
            return parent / "_secrets" / "mail.env"
        if (parent / "brain" / "_atlas").exists():
            return parent / "brain" / "_secrets" / "mail.env"

    default_root = Path(r"C:\Atlas") if os.name == "nt" else (Path.home() / "Atlas")
    return default_root / "brain" / "_secrets" / "mail.env"


SECRETS_PATH = resolve_default_secrets_path()

DEFAULT_HOSTS = {
    "gmail.com": "imap.gmail.com",
    "googlemail.com": "imap.gmail.com",
    "icloud.com": "imap.mail.me.com",
    "me.com": "imap.mail.me.com",
    "mac.com": "imap.mail.me.com",
    "outlook.com": "outlook.office365.com",
    "hotmail.com": "outlook.office365.com",
    "live.com": "outlook.office365.com",
    "office365.com": "outlook.office365.com",
    "t-online.de": "secureimap.t-online.de",
    "gmx.de": "imap.gmx.net",
    "gmx.net": "imap.gmx.net",
    "web.de": "imap.web.de",
    "posteo.de": "posteo.de",
    "mailbox.org": "imap.mailbox.org",
    "fastmail.com": "imap.fastmail.com",
    "yahoo.com": "imap.mail.yahoo.com",
    "zoho.com": "imappro.zoho.com",
    "zohomail.eu": "imappro.zoho.eu",
    "strato.de": "imap.strato.de",
    "ionos.de": "imap.ionos.de",
    "1und1.de": "imap.1und1.de",
}

STANDARD_FLAG_ALIASES = {
    "seen": "\\Seen",
    "read": "\\Seen",
    "flagged": "\\Flagged",
    "star": "\\Flagged",
    "starred": "\\Flagged",
    "answered": "\\Answered",
    "replied": "\\Answered",
    "draft": "\\Draft",
    "deleted": "\\Deleted",
}

MAIL_ENV_TEMPLATE = """# Atlas Mail Credentials (brain/_secrets/mail.env)
# Git-ignored & private (chmod 600). You can configure as many accounts as you like
# by choosing any uppercase identifier <ID> (e.g. PERSONAL, WORK, GMAIL, ICLOUD):
#
# MAIL_<ID>_LABEL="My Work Mail"
# MAIL_<ID>_HOST="imap.gmail.com"         # e.g. imap.gmail.com, outlook.office365.com, imap.mail.me.com, imap.strato.de
# MAIL_<ID>_PORT="993"                    # 993 (IMAPS SSL/TLS)
# MAIL_<ID>_USER="you@example.com"
# MAIL_<ID>_PASSWORD="your-app-password"  # For Gmail/Google Workspace/iCloud use a 16-char App Password
# MAIL_<ID>_ALLOW_WRITE="true"            # Optional: set to "false" to strictly block all write operations on this account
# MAIL_<ID>_TRASH_FOLDER=""               # Optional: custom Trash folder name (auto-detected via RFC 6154 \\Trash by default)
"""


_INVISIBLE_UNICODE_RX = re.compile(r"[\u034f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\xad]+")
_IMAP_FLAG_ATOM_RX = re.compile(r"^\\?[A-Za-z0-9_.$&+-]+$")
BULK_WRITE_THRESHOLD = 5


class _HTMLStripper(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("style", "script", "head"):
            self._skip_depth += 1
        elif self._skip_depth == 0 and t in ("p", "br", "div", "tr", "li", "h1", "h2", "h3", "h4"):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("style", "script", "head"):
            self._skip_depth = max(0, self._skip_depth - 1)

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self.parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self.parts)
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()]
        cleaned = "\n".join(lines)
        return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def html_to_text(html_content: str) -> str:
    stripper = _HTMLStripper()
    try:
        stripper.feed(html_content)
        return stripper.get_text()
    except Exception:
        return re.sub(r"<[^>]+>", " ", html_content).strip()


def decode_imap_utf7(s: str) -> str:
    """Decode modified UTF-7 used by IMAP folder names and Gmail labels (RFC 3501 §5.1.3)."""
    res: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        if s[i] == "&":
            end = s.find("-", i + 1)
            if end == -1:
                res.append(s[i:])
                break
            if end == i + 1:
                res.append("&")
            else:
                b64 = s[i + 1 : end].replace(",", "/")
                pad = (-len(b64)) % 4
                b64 += "=" * pad
                try:
                    res.append(base64.b64decode(b64).decode("utf-16-be"))
                except Exception:
                    res.append(s[i : end + 1])
            i = end + 1
        else:
            res.append(s[i])
            i += 1
    return "".join(res)


def encode_imap_utf7(s: str) -> str:
    """Encode string into modified UTF-7 for IMAP folder names and labels (RFC 3501 §5.1.3)."""
    res: list[str] = []
    non_ascii_buf: list[str] = []

    def flush_buf() -> None:
        if not non_ascii_buf:
            return
        utf16_bytes = "".join(non_ascii_buf).encode("utf-16-be")
        b64 = base64.b64encode(utf16_bytes).decode("ascii").rstrip("=").replace("/", ",")
        res.append(f"&{b64}-")
        non_ascii_buf.clear()

    for ch in s:
        code = ord(ch)
        if 0x20 <= code <= 0x7E:
            flush_buf()
            if ch == "&":
                res.append("&-")
            else:
                res.append(ch)
        else:
            non_ascii_buf.append(ch)
    flush_buf()
    return "".join(res)


def decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        parts = email.header.decode_header(value)
    except Exception:
        return re.sub(r"\s*[\r\n]+\s*", " ", str(value)).strip()
    try:
        out = str(email.header.make_header(parts))
    except Exception:
        decoded: list[str] = []
        for content, charset in parts:
            if isinstance(content, bytes):
                enc = charset or "utf-8"
                try:
                    decoded.append(content.decode(enc, errors="replace"))
                except LookupError:
                    decoded.append(content.decode("utf-8", errors="replace"))
            else:
                decoded.append(str(content))
        out = "".join(decoded)
    return re.sub(r"\s*[\r\n]+\s*", " ", out).strip()


def load_accounts(env_path: Path | None = None) -> dict[str, dict[str, Any]]:
    target_env = env_path or SECRETS_PATH
    if not target_env.exists():
        return {}
    raw_env: dict[str, str] = {}
    for line in target_env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
            v = v[1:-1]
        raw_env[k] = v

    accounts: dict[str, dict[str, Any]] = {}
    pattern = re.compile(
        r"^MAIL_([A-Z0-9_]+)_(HOST|PORT|USER|PASSWORD|PASS|LABEL|DEFAULT_FOLDER|ALLOW_WRITE|TRASH_FOLDER|SSL)$"
    )
    for k, v in raw_env.items():
        m = pattern.match(k)
        if not m:
            continue
        acc_id = m.group(1).lower()
        field = m.group(2).lower()
        if field == "pass":
            field = "password"
        accounts.setdefault(acc_id, {"id": acc_id})[field] = v

    for acc_id, acc in list(accounts.items()):
        user = acc.get("user", "").strip()
        if not user or user.startswith("DEIN_") or acc.get("password", "").startswith("DEIN_"):
            acc["configured"] = False
        else:
            acc["configured"] = bool(acc.get("password"))
        if not acc.get("host") and "@" in user:
            domain = user.split("@", 1)[1].lower()
            acc["host"] = DEFAULT_HOSTS.get(domain, f"imap.{domain}")
        acc["port"] = int(acc.get("port", 993))
        acc.setdefault("label", acc_id)
        allow_write_raw = str(acc.get("allow_write", "true")).strip().lower()
        acc["allow_write"] = allow_write_raw not in ("false", "0", "no", "off", "readonly")
        ssl_raw = str(acc.get("ssl", "true")).strip().lower()
        if ssl_raw in ("plain", "plaintext", "insecure"):
            acc["ssl_mode"] = "plain"
            acc["ssl"] = False
        elif ssl_raw in ("false", "0", "no", "off", "starttls"):
            acc["ssl_mode"] = "starttls"
            acc["ssl"] = False
        else:
            acc["ssl_mode"] = "ssl"
            acc["ssl"] = True
    return accounts


def _is_loopback_host(host: str) -> bool:
    """Return True strictly for local loopback hosts (`127.0.0.1`, `::1`, `localhost`)."""
    h = str(host or "").strip().lower().strip("[]")
    return h in ("127.0.0.1", "::1", "localhost")


def safe_logout(conn: imaplib.IMAP4 | None) -> None:
    """Close an IMAP connection safely without masking earlier exceptions."""
    if conn is None:
        return
    try:
        conn.logout()
    except Exception:
        pass


def connect_imap(acc: dict[str, Any]) -> imaplib.IMAP4:
    if not acc.get("configured"):
        raise RuntimeError(
            f"Account '{acc['id']}' ist in {SECRETS_PATH} noch nicht vollständig hinterlegt (USER/PASSWORD prüfen)."
        )
    host = acc["host"]
    port = acc["port"]
    user = acc["user"]
    password = acc["password"]
    # Strip spaces if 16-char App Password was pasted in 4x4 blocks
    if len(password.replace(" ", "")) == 16 and " " in password:
        password = password.replace(" ", "")

    ssl_mode = str(acc.get("ssl_mode") or ("ssl" if acc.get("ssl", True) else "starttls")).strip().lower()
    is_loopback = _is_loopback_host(host)
    allow_plain_env = str(os.environ.get("ATLAS_MAIL_ALLOW_PLAINTEXT_LOCALHOST", "")).strip().lower() in ("1", "true", "yes")

    ctx = ssl.create_default_context()
    if ssl_mode == "ssl":
        conn: imaplib.IMAP4 = imaplib.IMAP4_SSL(host, port, ssl_context=ctx, timeout=20)
    elif ssl_mode == "plain":
        if not is_loopback:
            raise RuntimeError(
                f"Klartext-IMAP (SSL='plain') ist aus Sicherheitsgründen nur für Loopback (127.0.0.1/::1/localhost) zulässig, nicht für '{host}'."
            )
        conn = imaplib.IMAP4(host, port, timeout=20)
    else:
        conn = imaplib.IMAP4(host, port, timeout=20)
        if not (is_loopback and allow_plain_env):
            try:
                conn.starttls(ssl_context=ctx)
            except Exception as exc:
                safe_logout(conn)
                raise RuntimeError(f"STARTTLS-Upgrade für {host}:{port} fehlgeschlagen: {exc}") from exc
    conn.login(user, password)
    return conn


def get_server_capabilities(conn: imaplib.IMAP4) -> set[str]:
    """Return uppercase IMAP capability tokens after login (e.g. MOVE, UIDPLUS, X-GM-EXT-1)."""
    caps: set[str] = {
        (c.decode("ascii", errors="replace") if isinstance(c, bytes) else str(c)).upper()
        for c in getattr(conn, "capabilities", ())
    }
    try:
        typ, data = conn.capability()
        if typ == "OK" and data:
            for item in data:
                if item:
                    text = item.decode("ascii", errors="replace") if isinstance(item, bytes) else str(item)
                    for token in text.split():
                        caps.add(token.upper())
    except Exception:
        pass
    return caps


def list_imap_folders(conn: imaplib.IMAP4) -> list[dict[str, str]]:
    typ, data = conn.list()
    if typ != "OK" or not data:
        return []
    folders: list[dict[str, str]] = []
    pat_line = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?:"(?P<delim>[^"]*)"|NIL)\s+(?P<name>.+)$', re.I)
    pat_lit = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?:"(?P<delim>[^"]*)"|NIL)\s+\{\d+\}\s*$', re.I)
    for item in data:
        if not item:
            continue
        if isinstance(item, tuple) and len(item) >= 2:
            meta_b, lit_b = item[0], item[1]
            meta_s = meta_b.decode("utf-8", errors="replace") if isinstance(meta_b, bytes) else str(meta_b)
            m_lit = pat_lit.match(meta_s.strip())
            if not m_lit:
                continue
            flags = m_lit.group("flags")
            raw_name = lit_b.decode("utf-8", errors="replace") if isinstance(lit_b, bytes) else str(lit_b)
        else:
            line = item.decode("utf-8", errors="replace") if isinstance(item, bytes) else str(item)
            m = pat_line.match(line.strip())
            if not m:
                continue
            flags = m.group("flags")
            raw_name = m.group("name").strip()
            if raw_name.startswith('"') and raw_name.endswith('"') and len(raw_name) >= 2:
                raw_name = raw_name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        folders.append(
            {
                "raw": raw_name,
                "name": decode_imap_utf7(raw_name),
                "flags": flags,
            }
        )
    return folders


def quote_folder(folder: str) -> str:
    """Quote an IMAP mailbox name if needed for imaplib commands."""
    f = folder.strip()
    if f.startswith('"') and f.endswith('"'):
        return f
    if any(ch in f for ch in (' ', '"', '\\', '(', ')', '[', ']', '{', '}', '&')):
        escaped = f.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return f


def resolve_folder_name(
    conn: imaplib.IMAP4,
    requested_folder: str,
    folders_cache: list[dict[str, str]] | None = None,
    must_exist: bool = True,
) -> tuple[str, str]:
    """
    Resolve a user-supplied folder name (decoded UTF-8 or raw modified UTF-7)
    into (raw_imap_name, decoded_display_name).
    """
    req = requested_folder.strip()
    if req.upper() == "INBOX":
        return "INBOX", "INBOX"

    folders = folders_cache if folders_cache is not None else list_imap_folders(conn)
    # 1. Exact match on raw or decoded name
    for f in folders:
        if req == f["raw"] or req == f["name"]:
            return f["raw"], f["name"]
    # 2. Case-insensitive match on raw or decoded name
    req_lower = req.lower()
    for f in folders:
        if req_lower == f["raw"].lower() or req_lower == f["name"].lower():
            return f["raw"], f["name"]

    if must_exist:
        available = ", ".join(f["name"] for f in folders)
        raise RuntimeError(
            f"IMAP-Ordner '{requested_folder}' existiert nicht. Verfügbare Ordner: {available}"
        )

    raw_encoded = encode_imap_utf7(req)
    return raw_encoded, decode_imap_utf7(raw_encoded)


def detect_trash_folder(conn: imaplib.IMAP4, acc: dict[str, Any]) -> tuple[str, str]:
    """Detect the Trash / Papierkorb folder via RFC 6154 \\Trash flag or common names."""
    folders = list_imap_folders(conn)
    if acc.get("trash_folder"):
        return resolve_folder_name(conn, acc["trash_folder"], folders_cache=folders, must_exist=True)

    # 1. RFC 6154 Special-Use \Trash flag
    for f in folders:
        if "\\trash" in f["flags"].lower():
            return f["raw"], f["name"]

    # 2. Well-known Trash names
    trash_candidates = (
        "[gmail]/papierkorb",
        "[gmail]/trash",
        "[google mail]/papierkorb",
        "[google mail]/trash",
        "trash",
        "papierkorb",
        "deleted items",
        "deleted messages",
        "gelöschte elemente",
        "geloeschte elemente",
        "inbox.trash",
        "inbox/trash",
    )
    for cand in trash_candidates:
        for f in folders:
            if f["name"].lower() == cand or f["raw"].lower() == cand:
                return f["raw"], f["name"]

    available = ", ".join(f"{f['name']} ({f['flags']})" for f in folders)
    raise RuntimeError(
        f"Konnte keinen Papierkorb-Ordner (\\Trash) automatisch erkennen. "
        f"Bitte gib ihn explizit mit --trash-folder an. Verfügbare Ordner: {available}"
    )


def _extract_imap_paren_group(meta_text: str, keyword: str) -> str:
    """Extract content inside `KEYWORD (...)` respecting quoted strings, escapes, and nested parens."""
    m = re.search(rf"\b{re.escape(keyword)}\s*\(", meta_text, flags=re.IGNORECASE)
    if not m:
        return ""
    start = m.end()
    n = len(meta_text)
    depth = 1
    in_q = False
    i = start
    while i < n:
        ch = meta_text[i]
        if in_q:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_q = False
        else:
            if ch == '"':
                in_q = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return meta_text[start:i]
        i += 1
    return meta_text[start:]


def _tokenize_imap_list(raw_inner: str) -> list[str]:
    """Split an IMAP parenthesized list into tokens, honoring quoted strings with spaces/parens/escapes."""
    tokens: list[str] = []
    n = len(raw_inner)
    i = 0
    while i < n:
        while i < n and raw_inner[i].isspace():
            i += 1
        if i >= n:
            break
        if raw_inner[i] == '"':
            i += 1
            buf: list[str] = []
            while i < n:
                ch = raw_inner[i]
                if ch == "\\" and i + 1 < n:
                    buf.append(raw_inner[i + 1])
                    i += 2
                    continue
                if ch == '"':
                    i += 1
                    break
                buf.append(ch)
                i += 1
            tok = "".join(buf)
            if tok:
                tokens.append(tok)
        else:
            j = i
            while j < n and not raw_inner[j].isspace():
                j += 1
            tok = raw_inner[i:j]
            if tok:
                tokens.append(tok)
            i = j
    return tokens


def parse_imap_flags_and_labels(meta_text: str) -> tuple[list[str], list[str]]:
    """Extract FLAGS and X-GM-LABELS lists from an IMAP FETCH response line (quote- & paren-safe)."""
    flags: list[str] = []
    labels: list[str] = []

    raw_flags = _extract_imap_paren_group(meta_text, "FLAGS").strip()
    if raw_flags:
        flags = [tok.strip() for tok in raw_flags.split() if tok.strip()]

    raw_labels = _extract_imap_paren_group(meta_text, "X-GM-LABELS").strip()
    if raw_labels:
        tokens = _tokenize_imap_list(raw_labels)
        labels = [decode_imap_utf7(t) for t in tokens if t]

    return flags, labels


def resolve_brain_dir(explicit_root: str | None = None, secrets_path: Path | None = None) -> Path:
    """Locate <ROOT>/brain directory for state.json and inbox/ provenance stubs."""
    if explicit_root:
        rp = Path(explicit_root).expanduser().resolve()
        if (rp / "_atlas").exists() or rp.name == "brain":
            return rp
        return rp / "brain"
    sec = secrets_path or SECRETS_PATH
    if sec.parent.name == "_secrets":
        return sec.parent.parent
    root_env = os.environ.get("ATLAS_ROOT")
    if root_env:
        rp = Path(root_env).expanduser().resolve()
        return rp if (rp / "_atlas").exists() else (rp / "brain")
    default_root = Path(r"C:\Atlas") if os.name == "nt" else (Path.home() / "Atlas")
    return default_root / "brain"


def _split_ics_prop_line(line: str) -> tuple[str, str] | None:
    """Split an iCalendar content line into `(prop_name, value)` respecting quoted parameter colons."""
    if not line or ":" not in line:
        return None
    in_q = False
    colon_idx = -1
    for i, ch in enumerate(line):
        if ch == '"':
            in_q = not in_q
        elif ch == ":" and not in_q:
            colon_idx = i
            break
    if colon_idx <= 0:
        return None
    lhs = line[:colon_idx]
    val = line[colon_idx + 1 :]
    # Property name is before the first unquoted `;`
    semi_idx = -1
    in_q = False
    for i, ch in enumerate(lhs):
        if ch == '"':
            in_q = not in_q
        elif ch == ";" and not in_q:
            semi_idx = i
            break
    prop = (lhs[:semi_idx] if semi_idx != -1 else lhs).upper().strip()
    return (prop, val) if prop else None


def _unescape_ics_val(val: str) -> str:
    """Unescape RFC 5545 TEXT escapes (`\\n`, `\\N`, `\\,`, `\\;`, `\\\\`) in a single pass."""
    s = str(val or "")
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        if s[i] == "\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt in ("n", "N"):
                out.append(" ")
            elif nxt in (",", ";", "\\"):
                out.append(nxt)
            else:
                out.append(nxt)
            i += 2
        else:
            out.append(s[i])
            i += 1
    return "".join(out).strip()


def sanitize_attachment_filename(
    raw_name: str,
    fallback: str = "attachment",
    allow_spaces: bool = True,
) -> str:
    """Sanitize an untrusted email attachment filename against traversal, dotfiles, and empty/reserved names."""
    base = str(raw_name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    allowed_rx = r"[^A-Za-z0-9._ -]" if allow_spaces else r"[^A-Za-z0-9._-]"
    safe = re.sub(allowed_rx, "_", base).strip()
    safe = safe.lstrip(". ").rstrip(". ")
    while ".." in safe:
        safe = safe.replace("..", "_")
    safe = safe.strip("_ .")
    if not safe or safe in (".", ".."):
        return fallback
    return safe


def _unique_attachment_path(save_dir: Path, safe_name: str, reserved: set[str] | None = None) -> Path:
    """Return a non-colliding path strictly inside `save_dir`, appending `_2`, `_3`, ... when needed."""
    cand_name = safe_name
    stem = Path(safe_name).stem
    suffix = Path(safe_name).suffix
    idx = 2
    while (save_dir / cand_name).exists() or (reserved is not None and cand_name in reserved):
        cand_name = f"{stem}_{idx}{suffix}"
        idx += 1
    if reserved is not None:
        reserved.add(cand_name)
    return save_dir / cand_name


def _parse_ics_events_fallback(text: str) -> list[dict[str, str]]:
    """Standalone stack-based RFC 5545 VEVENT parser (fallback when `atlas_lib.caldav_provider` is unavailable)."""
    unfolded = re.sub(r"\r?\n[ \t]", "", text)
    events: list[dict[str, str]] = []
    stack: list[str] = []
    cur: dict[str, str] | None = None
    for raw_line in unfolded.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        up = line.upper()
        if up.startswith("BEGIN:"):
            comp = up.split(":", 1)[1].strip()
            stack.append(comp)
            if comp == "VEVENT" and cur is None:
                cur = {}
            continue
        if up.startswith("END:"):
            comp = up.split(":", 1)[1].strip()
            if comp == "VEVENT" and cur is not None and stack and stack[-1] == "VEVENT":
                if cur:
                    events.append(cur)
                cur = None
            if stack and stack[-1] == comp:
                stack.pop()
            continue
        if cur is None or not stack or stack[-1] != "VEVENT":
            continue
        parsed = _split_ics_prop_line(line)
        if not parsed:
            continue
        prop, val = parsed
        if prop in ("SUMMARY", "DTSTART", "DTEND", "LOCATION", "UID"):
            cur[prop.lower()] = _unescape_ics_val(val)
    return events


def parse_ics_events(ics_bytes: bytes) -> list[dict[str, str]]:
    """Parse top-level RFC 5545 VEVENT summaries via shared `caldav_provider` parser (standalone fallback included)."""
    text = ics_bytes.decode("utf-8", errors="replace")
    try:
        from atlas_lib import caldav_provider as _cp  # type: ignore[import-not-found]

        vevs = _cp.parse_ics_vevents(text)
        out: list[dict[str, str]] = []
        for vev in vevs:
            props = vev.get("props") or {}
            ev: dict[str, str] = {}
            for prop in ("SUMMARY", "DTSTART", "DTEND", "LOCATION", "UID"):
                pair = props.get(prop)
                if pair:
                    val_un = _cp._ics_unescape(pair[1])
                    ev[prop.lower()] = re.sub(r"[\r\n]+", " ", val_un).strip()
            if ev:
                out.append(ev)
        return out
    except Exception:
        return _parse_ics_events_fallback(text)


def extract_body_and_attachments(
    msg: email.message.Message,
    save_dir: Path | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[dict[str, Any]] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            ctype = part.get_content_type().lower()
            cdisp = str(part.get("Content-Disposition") or "")
            filename = part.get_filename()
            if filename:
                filename = decode_mime_header(filename)

            is_inline_cal = ctype in ("text/calendar", "application/ics")
            if filename or "attachment" in cdisp.lower() or is_inline_cal:
                payload = part.get_payload(decode=True) or b""
                eff_name = filename or ("invite.ics" if is_inline_cal else "unnamed_attachment")
                att_info: dict[str, Any] = {
                    "filename": eff_name,
                    "content_type": ctype,
                    "size_bytes": len(payload),
                }
                if save_dir and payload:
                    save_dir.mkdir(parents=True, exist_ok=True)
                    fb_name = "invite.ics" if is_inline_cal else "unnamed_attachment"
                    safe_name = sanitize_attachment_filename(eff_name, fallback=fb_name, allow_spaces=True)
                    target = _unique_attachment_path(save_dir, safe_name)
                    if target.resolve().parent != save_dir.resolve():
                        raise RuntimeError(f"Unsafe attachment path rejected: {eff_name!r}")
                    target.write_bytes(payload)
                    att_info["saved_to"] = str(target)
                if is_inline_cal or eff_name.lower().endswith((".ics", ".vcs")):
                    att_info["ics_events"] = parse_ics_events(payload)
                attachments.append(att_info)
                continue

            if ctype == "text/plain":
                payload = part.get_payload(decode=True)
                if payload is not None:
                    charset = part.get_content_charset() or "utf-8"
                    try:
                        plain_parts.append(payload.decode(charset, errors="replace"))
                    except LookupError:
                        plain_parts.append(payload.decode("utf-8", errors="replace"))
            elif ctype == "text/html":
                payload = part.get_payload(decode=True)
                if payload is not None:
                    charset = part.get_content_charset() or "utf-8"
                    try:
                        html_parts.append(payload.decode(charset, errors="replace"))
                    except LookupError:
                        html_parts.append(payload.decode("utf-8", errors="replace"))
    else:
        ctype_single = msg.get_content_type().lower()
        payload = msg.get_payload(decode=True)
        if payload is not None:
            if ctype_single in ("text/calendar", "application/ics"):
                eff_name = decode_mime_header(msg.get_filename()) or "invite.ics"
                att_info = {
                    "filename": eff_name,
                    "content_type": ctype_single,
                    "size_bytes": len(payload),
                    "ics_events": parse_ics_events(payload),
                }
                if save_dir and payload:
                    save_dir.mkdir(parents=True, exist_ok=True)
                    safe_name = sanitize_attachment_filename(eff_name, fallback="invite.ics", allow_spaces=True)
                    target = _unique_attachment_path(save_dir, safe_name)
                    if target.resolve().parent != save_dir.resolve():
                        raise RuntimeError(f"Unsafe attachment path rejected: {eff_name!r}")
                    target.write_bytes(payload)
                    att_info["saved_to"] = str(target)
                attachments.append(att_info)
            else:
                charset = msg.get_content_charset() or "utf-8"
                try:
                    text = payload.decode(charset, errors="replace")
                except LookupError:
                    text = payload.decode("utf-8", errors="replace")
                if ctype_single == "text/html":
                    html_parts.append(text)
                else:
                    plain_parts.append(text)

    body = "\n".join(plain_parts).strip()
    if not body and html_parts:
        body = html_to_text("\n".join(html_parts))
    return body, attachments


def parse_message_bytes(
    uid: str,
    folder: str,
    raw_bytes: bytes,
    save_dir: Path | None = None,
    flags: list[str] | None = None,
    labels: list[str] | None = None,
) -> dict[str, Any]:
    msg = email.message_from_bytes(raw_bytes)
    subject = decode_mime_header(msg.get("Subject"))
    from_hdr = decode_mime_header(msg.get("From"))
    to_hdr = decode_mime_header(msg.get("To"))
    cc_hdr = decode_mime_header(msg.get("Cc"))
    date_hdr = decode_mime_header(msg.get("Date"))
    msg_id = decode_mime_header(msg.get("Message-ID"))
    in_reply_to = decode_mime_header(msg.get("In-Reply-To"))
    references = decode_mime_header(msg.get("References"))

    parsed_dt: dt.datetime | None = None
    if date_hdr:
        try:
            parsed_dt = email.utils.parsedate_to_datetime(date_hdr)
        except Exception:
            parsed_dt = None

    iso_date = parsed_dt.isoformat() if parsed_dt else date_hdr
    body, attachments = extract_body_and_attachments(msg, save_dir=save_dir)
    clean_body = re.sub(r"[\u034f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\xad]+", " ", body)
    snippet = re.sub(r"\s+", " ", clean_body).strip()[:500]

    return {
        "uid": uid,
        "folder": decode_imap_utf7(folder),
        "message_id": msg_id,
        "in_reply_to": in_reply_to,
        "references": references,
        "date": iso_date,
        "from": from_hdr,
        "to": to_hdr,
        "cc": cc_hdr,
        "subject": subject,
        "flags": flags if flags is not None else [],
        "labels": labels if labels is not None else [],
        "attachments": attachments,
        "snippet": snippet,
        "body": body,
    }


def _extract_fetch_parts(msg_data: list[Any]) -> tuple[bytes | None, list[str], list[str]]:
    """Extract raw message bytes, FLAGS, and X-GM-LABELS from imaplib fetch response."""
    raw_bytes: bytes | None = None
    meta_chunks: list[str] = []
    for item in msg_data:
        if isinstance(item, tuple):
            if len(item) >= 1 and isinstance(item[0], bytes):
                meta_chunks.append(item[0].decode("utf-8", errors="replace"))
            if len(item) >= 2 and isinstance(item[1], bytes):
                raw_bytes = item[1]
        elif isinstance(item, bytes):
            meta_chunks.append(item.decode("utf-8", errors="replace"))
    flags, labels = parse_imap_flags_and_labels(" ".join(meta_chunks))
    return raw_bytes, flags, labels


HEADER_PEEK_FIELDS = "FROM TO CC SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES CONTENT-TYPE"


def _resolve_since_iso(since_spec: str | None, today: dt.date | None = None) -> str | None:
    """Resolve `YYYY-MM-DD` or relative specs like `-2d`, `7d`, `-1w`, `today`, `yesterday` to ISO date."""
    if not since_spec or not str(since_spec).strip():
        return None
    raw = str(since_spec).strip().lower()
    ref = today or dt.date.today()
    if raw in ("today", "heute"):
        return ref.isoformat()
    if raw in ("yesterday", "gestern"):
        return (ref - dt.timedelta(days=1)).isoformat()
    m_rel = re.fullmatch(r"([+-]?)(\d+)\s*([dw])", raw)
    if m_rel:
        n = int(m_rel.group(2))
        days = n * (7 if m_rel.group(3) == "w" else 1)
        return (ref - dt.timedelta(days=days)).isoformat()
    return dt.date.fromisoformat(raw[:10]).isoformat()


def _format_imap_since(since_iso: str) -> str:
    resolved = _resolve_since_iso(since_iso) or since_iso[:10]
    d = dt.date.fromisoformat(resolved[:10])
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    return f"{d.day:02d}-{months[d.month - 1]}-{d.year}"


def _get_mailbox_uidvalidity(conn: imaplib.IMAP4, raw_folder: str, default: str = "1") -> str:
    """Return current mailbox UIDVALIDITY string (RFC 3501) after SELECT/EXAMINE."""
    try:
        _code, uv_list = conn.response("UIDVALIDITY")
        if uv_list and uv_list[-1]:
            val = uv_list[-1].decode("ascii", errors="replace") if isinstance(uv_list[-1], bytes) else str(uv_list[-1])
            m = re.search(r"(\d+)", val)
            if m:
                return m.group(1)
    except Exception:
        pass
    try:
        typ, st_data = conn.status(quote_folder(raw_folder), "(UIDVALIDITY)")
        if typ == "OK" and st_data and st_data[0]:
            s = st_data[0].decode("ascii", errors="replace") if isinstance(st_data[0], bytes) else str(st_data[0])
            m = re.search(r"UIDVALIDITY\s+(\d+)", s, re.I)
            if m:
                return m.group(1)
    except Exception:
        pass
    return default


def enforce_uidvalidity_guard(
    conn: imaplib.IMAP4,
    raw_folder: str,
    expected_uidvalidity: str | None,
    json_mode: bool = False,
) -> tuple[bool, str]:
    """Verify server UIDVALIDITY matches `--expect-uidvalidity` before any mutating UID operation."""
    if expected_uidvalidity is None or not str(expected_uidvalidity).strip():
        return True, ""
    exp_s = str(expected_uidvalidity).strip()
    typ, _ = conn.select(quote_folder(raw_folder), readonly=True)
    if typ != "OK":
        raise RuntimeError(f"Ordner '{decode_imap_utf7(raw_folder)}' konnte für UIDVALIDITY-Prüfung nicht geöffnet werden.")
    actual_s = _get_mailbox_uidvalidity(conn, raw_folder, default="")
    if actual_s != exp_s:
        disp = decode_imap_utf7(raw_folder)
        msg = (
            f"UIDVALIDITY-GUARD: Server meldet UIDVALIDITY={actual_s or '(unbekannt)'} für '{disp}', "
            f"erwartet wurde {exp_s}. Abbruch vor Schreibzugriff (UIDs könnten nach Mailbox-Rebuild neu vergeben sein)!"
        )
        if json_mode:
            print(
                json.dumps(
                    {
                        "status": "UIDVALIDITY_MISMATCH",
                        "folder": disp,
                        "expected_uidvalidity": exp_s,
                        "actual_uidvalidity": actual_s,
                        "message": msg,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"❌ {msg}", file=sys.stderr)
        return False, actual_s
    return True, actual_s


def _parse_batch_fetch_response(
    msg_data: list[Any],
    expected_uids: list[str],
) -> dict[str, tuple[bytes, list[str], list[str]]]:
    """Parse multi-message `imaplib` `UID FETCH` output into `{uid_str: (raw_bytes, flags, labels)}`."""
    grouped: list[tuple[list[str], bytes]] = []
    for item in msg_data or []:
        if not item:
            continue
        if isinstance(item, tuple):
            meta_s = item[0].decode("utf-8", errors="replace") if len(item) >= 1 and isinstance(item[0], bytes) else ""
            raw_b = item[1] if len(item) >= 2 and isinstance(item[1], bytes) else None
            if raw_b is not None:
                grouped.append(([meta_s], raw_b))
            elif meta_s and grouped:
                grouped[-1][0].append(meta_s)
        elif isinstance(item, bytes):
            if grouped:
                grouped[-1][0].append(item.decode("utf-8", errors="replace"))

    out: dict[str, tuple[bytes, list[str], list[str]]] = {}
    for idx_g, (meta_chunks, raw_b) in enumerate(grouped):
        meta_text = " ".join(meta_chunks)
        m_uid = re.search(r"\bUID\s+(\d+)\b", meta_text, re.I)
        if m_uid:
            u_str = m_uid.group(1)
        elif len(expected_uids) == 1 and idx_g == 0:
            u_str = str(expected_uids[0])
        elif idx_g < len(expected_uids):
            u_str = str(expected_uids[idx_g])
        else:
            continue
        flags, labels = parse_imap_flags_and_labels(meta_text)
        out[u_str] = (raw_b, flags, labels)
    return out


def _batch_uid_fetch(
    conn: imaplib.IMAP4,
    uids: list[str],
    fetch_spec: str,
    batch_size: int = 40,
) -> dict[str, tuple[bytes, list[str], list[str]]]:
    """Batch `UID FETCH` in 25–50er chunks instead of N+1 roundtrips (with safe per-UID fallback on partial miss)."""
    if not uids:
        return {}
    step = max(1, min(50, int(batch_size or 40)))
    fetched: dict[str, tuple[bytes, list[str], list[str]]] = {}
    for i in range(0, len(uids), step):
        chunk = [str(u) for u in uids[i : i + step]]
        uid_set = ",".join(chunk)
        chunk_parsed: dict[str, tuple[bytes, list[str], list[str]]] = {}
        try:
            typ, msg_data = conn.uid("fetch", uid_set, fetch_spec)
            if typ == "OK" and msg_data:
                chunk_parsed = _parse_batch_fetch_response(msg_data, chunk)
                fetched.update(chunk_parsed)
        except Exception:
            chunk_parsed = {}

        # Per-UID fallback only if server failed or dropped entries inside multi-UID chunk
        if len(chunk) > 1 and len(chunk_parsed) < len(chunk):
            for u_str in chunk:
                if u_str in fetched:
                    continue
                try:
                    t1, m1 = conn.uid("fetch", u_str, fetch_spec)
                    if t1 == "OK" and m1:
                        raw_b, flgs, lbls = _extract_fetch_parts(m1)
                        if raw_b is not None:
                            fetched[u_str] = (raw_b, flgs, lbls)
                except Exception:
                    continue
    return fetched


def fetch_messages_in_folder(
    conn: imaplib.IMAP4,
    folder: str,
    limit: int = 50,
    since: str | None = None,
    unread_only: bool = False,
    flagged_only: bool = False,
    caps: set[str] | None = None,
    headers_only: bool = False,
    must_exist: bool = True,
) -> list[dict[str, Any]]:
    raw_folder, disp_folder = resolve_folder_name(conn, folder, must_exist=must_exist)
    typ, _ = conn.select(quote_folder(raw_folder), readonly=True)
    if typ != "OK":
        if must_exist:
            raise RuntimeError(f"Ordner '{disp_folder}' konnte nicht im Lesemodus geöffnet werden.")
        return []

    if caps is None:
        caps = get_server_capabilities(conn)
    has_gm_labels = "X-GM-EXT-1" in caps

    criteria: list[str] = []
    if unread_only:
        criteria.append("UNSEEN")
    if flagged_only:
        criteria.append("FLAGGED")
    if since:
        criteria.append(f"SINCE {_format_imap_since(since)}")
    search_str = "(" + " ".join(criteria) + ")" if criteria else "ALL"

    typ, data = conn.uid("search", None, search_str)
    if typ != "OK" or not data or not data[0]:
        return []

    uids = [u.decode("ascii") for u in data[0].split()]
    if limit > 0:
        uids = uids[-limit:]

    if headers_only:
        body_spec = f"BODY.PEEK[HEADER.FIELDS ({HEADER_PEEK_FIELDS})]"
        chunk_sz = 50
    else:
        body_spec = "BODY.PEEK[]"
        chunk_sz = 25
    fetch_spec = f"(FLAGS X-GM-LABELS {body_spec})" if has_gm_labels else f"(FLAGS {body_spec})"

    ordered_uids = list(reversed(uids))
    batch_map = _batch_uid_fetch(conn, ordered_uids, fetch_spec, batch_size=chunk_sz)
    results: list[dict[str, Any]] = []
    for uid in ordered_uids:
        entry = batch_map.get(uid)
        if not entry:
            continue
        raw_bytes, flags, labels = entry
        parsed = parse_message_bytes(uid, raw_folder, raw_bytes, flags=flags, labels=labels)
        if headers_only:
            msg_hdr = email.message_from_bytes(raw_bytes)
            parsed["content_type"] = msg_hdr.get_content_type().lower()
        results.append(parsed)
    return results


def fetch_uid_previews(
    conn: imaplib.IMAP4,
    raw_folder: str,
    uids: list[str],
    caps: set[str] | None = None,
) -> list[dict[str, Any]]:
    """
    Fetch lightweight headers + FLAGS + X-GM-LABELS in readonly=True mode via batched `UID FETCH`
    to display a safe Pre-Flight Preview before any write operation.
    """
    typ, _ = conn.select(quote_folder(raw_folder), readonly=True)
    if typ != "OK":
        raise RuntimeError(f"Ordner '{decode_imap_utf7(raw_folder)}' konnte nicht im Lesemodus geöffnet werden.")

    if caps is None:
        caps = get_server_capabilities(conn)
    has_gm_labels = "X-GM-EXT-1" in caps
    fetch_spec = (
        "(FLAGS X-GM-LABELS BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO DATE MESSAGE-ID)])"
        if has_gm_labels
        else "(FLAGS BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO DATE MESSAGE-ID)])"
    )

    str_uids = [str(u) for u in uids]
    batch_map = _batch_uid_fetch(conn, str_uids, fetch_spec, batch_size=40)
    previews: list[dict[str, Any]] = []
    for uid in str_uids:
        entry = batch_map.get(uid)
        if not entry:
            raise RuntimeError(
                f"Nachricht mit UID {uid} wurde im Ordner '{decode_imap_utf7(raw_folder)}' nicht gefunden."
            )
        raw_bytes, flags, labels = entry
        msg = email.message_from_bytes(raw_bytes)
        subject = decode_mime_header(msg.get("Subject")) or "(Kein Betreff)"
        from_hdr = decode_mime_header(msg.get("From")) or "(Unbekannter Absender)"
        to_hdr = decode_mime_header(msg.get("To"))
        date_hdr = decode_mime_header(msg.get("Date"))
        msg_id = decode_mime_header(msg.get("Message-ID"))
        previews.append(
            {
                "uid": uid,
                "folder": decode_imap_utf7(raw_folder),
                "date": date_hdr,
                "from": from_hdr,
                "to": to_hdr,
                "subject": subject,
                "message_id": msg_id,
                "flags": flags,
                "labels": labels,
            }
        )
    return previews


def normalize_uids(raw_uids: list[str]) -> list[str]:
    """Parse space- or comma-separated UID arguments and validate they are positive integers."""
    result: list[str] = []
    for token in raw_uids:
        for part in re.split(r"[,\s]+", str(token).strip()):
            if not part:
                continue
            if not part.isdigit() or int(part) <= 0:
                raise ValueError(f"Ungültige Nachrichten-UID: '{part}' (muss eine positive Zahl sein).")
            if part not in result:
                result.append(part)
    if not result:
        raise ValueError("Mindestens eine gültige UID muss angegeben werden.")
    return result


def normalize_flag_list(raw_items: list[str] | str | None) -> list[str]:
    """Normalize and RFC-3501-validate user-specified IMAP flags (resolving aliases like 'seen' -> '\\Seen')."""
    if not raw_items:
        return []
    items = [raw_items] if isinstance(raw_items, str) else list(raw_items)
    flags: list[str] = []
    for item in items:
        s_item = str(item)
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in s_item):
            raise ValueError(
                f"Ungültiges IMAP-Flag/Keyword {s_item!r}: Steuerzeichen (CR/LF/NUL) sind nach RFC 3501 verboten."
            )
        for part in re.split(r"[, ]+", s_item.strip()):
            if not part:
                continue
            low = part.lower().lstrip("\\")
            if low in STANDARD_FLAG_ALIASES:
                canon = STANDARD_FLAG_ALIASES[low]
            else:
                if not _IMAP_FLAG_ATOM_RX.fullmatch(part):
                    raise ValueError(
                        f"Ungültiges IMAP-Flag/Keyword: '{part}' (erlaubt sind nur RFC-3501-Atoms wie \\Seen oder $Important)."
                    )
                canon = part
            if canon not in flags:
                flags.append(canon)
    return flags


def normalize_label_list(raw_items: list[str] | str | None) -> list[str]:
    """Normalize user-specified Gmail/IMAP labels."""
    if not raw_items:
        return []
    items = [raw_items] if isinstance(raw_items, str) else list(raw_items)
    labels: list[str] = []
    for item in items:
        for part in item.split(","):
            clean = part.strip()
            if clean and clean not in labels:
                labels.append(clean)
    return labels


def format_imap_label_list(labels: list[str]) -> str:
    """Format a list of labels into an IMAP parenthesized list with modified UTF-7 encoding."""
    encoded_parts: list[str] = []
    for lbl in labels:
        enc = encode_imap_utf7(lbl)
        if any(ch in enc for ch in (' ', '"', '\\', '(', ')')):
            escaped = enc.replace("\\", "\\\\").replace('"', '\\"')
            encoded_parts.append(f'"{escaped}"')
        else:
            encoded_parts.append(enc)
    return "(" + " ".join(encoded_parts) + ")"


def enforce_write_safety_gate(
    acc: dict[str, Any],
    action_title: str,
    action_details: str,
    previews: list[dict[str, Any]],
    dry_run: bool = False,
    assume_yes: bool = False,
    json_mode: bool = False,
    interactive: bool = False,
    allow_bulk: bool = False,
) -> bool:
    """
    Multi-stage Safety Gate for all write operations:
    1. Checks account-level write permission (MAIL_<ID>_ALLOW_WRITE).
    2. Prints a detailed Pre-Flight Preview of all affected messages.
    3. Stops if --dry-run is active.
    4. Enforces Bulk-Write-Guard (>5 UIDs require explicit --allow-bulk).
    5. Requires explicit confirmation (--yes flag after user approval in chat, or -i/--interactive prompt).
    Returns True if execution is approved, False otherwise.
    """
    if not acc.get("allow_write", True):
        raise RuntimeError(
            f"SAFETY GATE BLOCK: Schreibzugriffe sind für Konto [{acc['id']}] ({acc.get('user')}) "
            f"per Konfiguration (MAIL_{acc['id'].upper()}_ALLOW_WRITE=false) gesperrt."
        )

    if not json_mode:
        print("=" * 78)
        print(f"🛡️  ATLAS MAIL SAFETY GATE — {action_title}")
        print("=" * 78)
        print(f"Konto:   [{acc['id']}] {acc.get('label')} ({acc.get('user')})")
        print(f"Aktion:  {action_details}")
        if previews:
            print(f"Betroffene E-Mails ({len(previews)}):")
            for p in previews:
                flags_str = f" | FLAGS: {' '.join(p['flags'])}" if p.get("flags") else ""
                labels_str = f" | LABELS: {', '.join(p['labels'])}" if p.get("labels") else ""
                print(f"  • UID {p['uid']} ({p['folder']}) | {p['date']}")
                print(f"    Von:     {p['from']}")
                print(f"    Betreff: {p['subject']}{flags_str}{labels_str}")
        print("=" * 78)

    if dry_run:
        if json_mode:
            print(
                json.dumps(
                    {
                        "status": "DRY_RUN",
                        "account": acc["id"],
                        "action": action_title,
                        "details": action_details,
                        "affected_messages": previews,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print("ℹ️  [DRY-RUN] Vorschau beendet. Es wurden KEINE Änderungen am Postfach vorgenommen.")
        return False

    if len(previews) > BULK_WRITE_THRESHOLD and not allow_bulk:
        bulk_msg = (
            f"BULK-WRITE-GUARD: Diese Schreiboperation betrifft {len(previews)} E-Mails "
            f"(Limit ohne Bestätigung: {BULK_WRITE_THRESHOLD}). "
            f"Prüfe die Liste sorgfältig und übergib zusätzlich '--allow-bulk', um den Bulk-Eingriff freizugeben."
        )
        if json_mode:
            print(
                json.dumps(
                    {
                        "status": "BULK_GUARD_REQUIRED",
                        "message": bulk_msg,
                        "account": acc["id"],
                        "action": action_title,
                        "details": action_details,
                        "affected_count": len(previews),
                        "bulk_threshold": BULK_WRITE_THRESHOLD,
                        "affected_messages": previews,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"🛑 {bulk_msg}", file=sys.stderr)
        return False

    if assume_yes:
        return True

    if interactive and sys.stdin.isatty() and not json_mode:
        try:
            ans = input("❓ Soll diese Schreiboperation jetzt ausgeführt werden? [y/N]: ").strip().lower()
        except EOFError:
            ans = ""
        if ans in ("y", "yes", "j", "ja"):
            return True
        print("🚫 Abgebrochen durch Benutzer. Keine Änderungen vorgenommen.")
        return False

    msg = (
        "SAFETY GATE: Schreiboperation wurde noch NICHT ausgeführt (Vorschau-Modus). "
        "Zeige dem Nutzer zuerst die oben gelisteten E-Mails (UID, Betreff, Absender, target_folder/Flags) "
        "und führe den Befehl erst nach seiner expliziten Bestätigung mit '--yes' aus."
    )
    if json_mode:
        print(
            json.dumps(
                {
                    "status": "CONFIRMATION_REQUIRED",
                    "message": msg,
                    "account": acc["id"],
                    "action": action_title,
                    "details": action_details,
                    "affected_messages": previews,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(f"⚠️  {msg}", file=sys.stderr)
    return False


def execute_imap_move(
    conn: imaplib.IMAP4,
    raw_source_folder: str,
    raw_target_folder: str,
    uids: list[str],
    caps: set[str] | None = None,
) -> dict[str, Any]:
    """
    Execute an atomic IMAP MOVE (RFC 6851) if supported by the server,
    or safely fall back to COPY + STORE +FLAGS (\\Deleted) + UID EXPUNGE (RFC 4315 / RFC 3501).
    """
    if caps is None:
        caps = get_server_capabilities(conn)

    typ, _ = conn.select(quote_folder(raw_source_folder), readonly=False)
    if typ != "OK":
        raise RuntimeError(
            f"Quellordner '{decode_imap_utf7(raw_source_folder)}' konnte nicht im Schreibmodus geöffnet werden."
        )

    uid_set = ",".join(uids)
    quoted_target = quote_folder(raw_target_folder)
    method_used = "RFC6851_MOVE"

    if "MOVE" in caps:
        typ, data = conn.uid("MOVE", uid_set, quoted_target)
        if typ == "OK":
            return {
                "method": method_used,
                "uids": uids,
                "source_folder": decode_imap_utf7(raw_source_folder),
                "target_folder": decode_imap_utf7(raw_target_folder),
                "raw_target_folder": raw_target_folder,
            }

    # Fallback: RFC 3501 COPY + STORE (\Deleted) + EXPUNGE
    method_used = "FALLBACK_COPY_STORE_EXPUNGE"
    typ, copy_data = conn.uid("COPY", uid_set, quoted_target)
    if typ != "OK":
        raise RuntimeError(
            f"IMAP COPY nach '{decode_imap_utf7(raw_target_folder)}' fehlgeschlagen: {copy_data}"
        )

    typ, store_data = conn.uid("STORE", uid_set, "+FLAGS.SILENT", "(\\Deleted)")
    if typ != "OK":
        raise RuntimeError(
            f"IMAP STORE +FLAGS (\\Deleted) nach erfolgreichem COPY fehlgeschlagen: {store_data}"
        )

    if "UIDPLUS" in caps:
        conn.uid("EXPUNGE", uid_set)
        method_used = "FALLBACK_COPY_STORE_UID_EXPUNGE"
    else:
        conn.expunge()

    return {
        "method": method_used,
        "uids": uids,
        "source_folder": decode_imap_utf7(raw_source_folder),
        "target_folder": decode_imap_utf7(raw_target_folder),
        "raw_target_folder": raw_target_folder,
    }


def resolve_account(accounts: dict[str, dict[str, Any]], requested: str | None) -> dict[str, Any]:
    if not accounts:
        raise RuntimeError(
            f"Keine Accounts in {SECRETS_PATH} gefunden. Führe 'atlas_mail.py init' aus, um die Vorlage anzulegen."
        )
    if requested:
        key = requested.lower()
        if key in accounts:
            return accounts[key]
        for acc in accounts.values():
            if acc.get("user", "").lower() == key:
                return acc
        raise RuntimeError(f"Account '{requested}' nicht gefunden. Verfügbar: {', '.join(accounts.keys())}")
    for acc in accounts.values():
        if acc.get("configured"):
            return acc
    return next(iter(accounts.values()))


def _write_secrets_0600_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
        try:
            os.fsync(fd)
        except OSError:
            pass
    finally:
        os.close(fd)
    try:
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


def cmd_init(args: argparse.Namespace) -> int:
    """Create or extend <ROOT>/brain/_secrets/mail.env atomically with chmod 600."""
    SECRETS_PATH.parent.mkdir(parents=True, exist_ok=True)
    acc_id = re.sub(r"[^A-Z0-9_]", "_", (args.account or "MAIN").upper()).strip("_") or "MAIN"
    block = (
        f"\nMAIL_{acc_id}_LABEL=\"{args.label or acc_id.title()}\"\n"
        f"MAIL_{acc_id}_HOST=\"{args.host or ''}\"\n"
        f"MAIL_{acc_id}_PORT=\"{args.port or 993}\"\n"
        f"MAIL_{acc_id}_USER=\"{args.user or 'DEIN_LOGIN@example.com'}\"\n"
        f"MAIL_{acc_id}_PASSWORD=\"{args.password or 'DEIN_APP_PASSWORT'}\"\n"
        f"MAIL_{acc_id}_ALLOW_WRITE=\"true\"\n"
    )
    if not SECRETS_PATH.exists():
        _write_secrets_0600_atomic(SECRETS_PATH, MAIL_ENV_TEMPLATE + block)
        print(f"✅ {SECRETS_PATH} angelegt (chmod 600) mit Account-Block MAIL_{acc_id}_*.")
        return 0

    existing = SECRETS_PATH.read_text(encoding="utf-8")
    if f"MAIL_{acc_id}_USER" in existing and not getattr(args, "force", False):
        print(f"ℹ️  {SECRETS_PATH} enthält bereits MAIL_{acc_id}_*. Nutze --account <NEUE_ID> für ein weiteres Konto.")
        return 0

    _write_secrets_0600_atomic(SECRETS_PATH, existing.rstrip() + "\n" + block)
    print(f"✅ Account-Block MAIL_{acc_id}_* zu {SECRETS_PATH} hinzugefügt.")
    return 0


def cmd_accounts(args: argparse.Namespace) -> int:
    accounts = load_accounts()
    if not accounts:
        print(f"Keine Accounts in {SECRETS_PATH} definiert. Nutze 'init' zum Anlegen einer Vorlage.")
        return 1
    for acc_id, acc in accounts.items():
        status = "NOT_CONFIGURED"
        inbox_count = "-"
        feature_str = "-"
        if acc.get("configured"):
            try:
                conn = connect_imap(acc)
                caps = get_server_capabilities(conn)
                features = [f for f in ("MOVE", "UIDPLUS", "X-GM-EXT-1") if f in caps]
                feature_str = ",".join(features) if features else "IMAP4rev1"
                typ, data = conn.select("INBOX", readonly=True)
                if typ == "OK" and data and data[0]:
                    inbox_count = data[0].decode("ascii", errors="replace")
                status = "OK"
                safe_logout(conn)
            except Exception as e:
                status = f"ERROR: {e}"
        write_mode = "WRITE_ENABLED (gated)" if acc.get("allow_write", True) else "STRICT_READONLY"
        print(
            f"[{acc_id}] {acc.get('label')} | {acc.get('user')} | {acc.get('host')}:{acc.get('port')} | "
            f"Status: {status} | INBOX: {inbox_count} | IMAP: {feature_str} | Mode: {write_mode}"
        )
    return 0


def cmd_folders(args: argparse.Namespace) -> int:
    accounts = load_accounts()
    acc = resolve_account(accounts, args.account)
    conn = connect_imap(acc)
    try:
        folders = list_imap_folders(conn)
        if getattr(args, "json", False):
            print(json.dumps(folders, ensure_ascii=False, indent=2))
            return 0
        for f in folders:
            count = "-"
            if "\\Noselect" not in f["flags"]:
                typ, data = conn.select(quote_folder(f["raw"]), readonly=True)
                if typ == "OK" and data and data[0]:
                    count = data[0].decode("ascii", errors="replace")
            print(f"{f['name']:<40} (raw: {f['raw']:<35}) | msgs: {count:<6} | flags: {f['flags']}")
    finally:
        safe_logout(conn)
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    accounts = load_accounts()
    acc = resolve_account(accounts, args.account)
    conn = connect_imap(acc)
    try:
        body_chars = max(80, int(getattr(args, "body_chars", 500) or 500))
        with_body = bool(getattr(args, "with_body", False) or getattr(args, "body_chars", None) is not None)
        msgs = fetch_messages_in_folder(
            conn,
            folder=args.folder,
            limit=args.limit,
            since=args.since,
            unread_only=args.unread,
            flagged_only=getattr(args, "flagged", False),
            headers_only=not with_body,
        )
        if with_body:
            for m in msgs:
                if m.get("body"):
                    cb = re.sub(r"[\u034f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\xad]+", " ", m["body"])
                    m["snippet"] = re.sub(r"\s+", " ", cb).strip()[:body_chars]
        if args.json:
            for m in msgs:
                m.pop("body", None)
            print(json.dumps(msgs, ensure_ascii=False, indent=2))
            return 0
        print(f"=== Account: [{acc['id']}] {acc['user']} | Folder: {args.folder} ({len(msgs)} Treffer) ===")
        for m in msgs:
            att_str = (
                f" [📎 {len(m['attachments'])}: {', '.join(a['filename'] for a in m['attachments'])}]"
                if m["attachments"]
                else (" [📎 multipart]" if str(m.get("content_type", "")).startswith("multipart/mixed") else "")
            )
            flag_badges: list[str] = []
            if "\\Seen" not in m.get("flags", []):
                flag_badges.append("UNSEEN")
            if "\\Flagged" in m.get("flags", []):
                flag_badges.append("★")
            if "\\Answered" in m.get("flags", []):
                flag_badges.append("↩")
            badge_str = f" [{' '.join(flag_badges)}]" if flag_badges else ""
            lbl_str = f" [🏷️ {', '.join(m['labels'])}]" if m.get("labels") else ""
            print(f"- UID {m['uid']}{badge_str} | {m['date']} | Von: {m['from']} -> An: {m['to']}")
            print(f"  Betreff: {m['subject']}{att_str}{lbl_str}")
            if m["snippet"]:
                print(f"  Auszug:  {m['snippet']}")
    finally:
        safe_logout(conn)
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    accounts = load_accounts()
    acc = resolve_account(accounts, args.account)
    conn = connect_imap(acc)
    try:
        caps = get_server_capabilities(conn)
        raw_folder, disp_folder = resolve_folder_name(conn, args.folder, must_exist=True)
        typ, _ = conn.select(quote_folder(raw_folder), readonly=True)
        if typ != "OK":
            raise RuntimeError(f"Ordner '{disp_folder}' konnte nicht geöffnet werden.")
        fetch_spec = "(FLAGS X-GM-LABELS BODY.PEEK[])" if "X-GM-EXT-1" in caps else "(FLAGS BODY.PEEK[])"
        save_dir = Path(args.save_attachments) if args.save_attachments else None
        raw_uids = args.uid if isinstance(args.uid, list) else [args.uid]
        uids = normalize_uids([str(u) for u in raw_uids])
        batch_map = _batch_uid_fetch(conn, uids, fetch_spec, batch_size=25)
        parsed_items: list[dict[str, Any]] = []
        for u_str in uids:
            entry = batch_map.get(u_str)
            if not entry:
                raise RuntimeError(f"Nachricht UID {u_str} nicht gefunden.")
            raw_bytes, flags, labels = entry
            parsed_items.append(
                parse_message_bytes(
                    u_str,
                    raw_folder,
                    raw_bytes,
                    save_dir=save_dir,
                    flags=flags,
                    labels=labels,
                )
            )
        if args.json:
            out_obj: Any = parsed_items[0] if len(parsed_items) == 1 else parsed_items
            print(json.dumps(out_obj, ensure_ascii=False, indent=2))
            return 0
        for idx_i, parsed in enumerate(parsed_items):
            if idx_i > 0:
                print("\n" + "=" * 72)
            print(f"UID:        {parsed['uid']} ({parsed['folder']})")
            print(f"Message-ID: {parsed['message_id']}")
            print(f"Datum:      {parsed['date']}")
            print(f"Von:        {parsed['from']}")
            print(f"An:         {parsed['to']}")
            if parsed["cc"]:
                print(f"Cc:         {parsed['cc']}")
            print(f"Betreff:    {parsed['subject']}")
            print(f"FLAGS:      {' '.join(parsed['flags']) if parsed['flags'] else '(keine)'}")
            if parsed["labels"]:
                print(f"LABELS:     {', '.join(parsed['labels'])}")
            if parsed["attachments"]:
                print("Anhänge:")
                for a in parsed["attachments"]:
                    saved_note = f" -> gespeichert unter {a['saved_to']}" if a.get("saved_to") else ""
                    print(f"  - {a['filename']} ({a['content_type']}, {a['size_bytes']} Bytes){saved_note}")
            print("-" * 72)
            print(parsed["body"])
        return 0
    finally:
        safe_logout(conn)


def _build_server_uid_search_criteria(query: str, since: str | None = None) -> str | None:
    """Build safe RFC 3501 ASCII UID SEARCH criteria, or return None if client-side fallback is safer."""
    q_clean = query.strip()
    if not q_clean:
        return None
    # Server-side un-charsetted IMAP UID SEARCH is reliable for printable ASCII without control chars
    if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in q_clean):
        return None
    esc = q_clean.replace("\\", "\\\\").replace('"', '\\"')
    or_expr = f'OR OR SUBJECT "{esc}" FROM "{esc}" OR TO "{esc}" TEXT "{esc}"'
    if since:
        return f"(SINCE {_format_imap_since(since)} {or_expr})"
    return f"({or_expr})"


def _message_matches_query(m: dict[str, Any], q_low: str) -> bool:
    return (
        q_low in m["subject"].lower()
        or q_low in m["from"].lower()
        or q_low in m["to"].lower()
        or q_low in m["body"].lower()
        or any(q_low in a["filename"].lower() for a in m["attachments"])
        or any(q_low in lbl.lower() for lbl in m.get("labels", []))
    )


def _message_sort_ts(m: dict[str, Any]) -> float:
    """Parse message ISO/RFC2822 date into a comparable UTC epoch float for chronological sorting."""
    raw = str(m.get("date") or "").strip()
    if not raw:
        return 0.0
    try:
        d = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.astimezone(dt.timezone.utc).timestamp()
    except ValueError:
        pass
    try:
        d2 = email.utils.parsedate_to_datetime(raw)
        if d2.tzinfo is None:
            d2 = d2.replace(tzinfo=dt.timezone.utc)
        return d2.astimezone(dt.timezone.utc).timestamp()
    except Exception:
        return 0.0


def cmd_search(args: argparse.Namespace) -> int:
    accounts = load_accounts()
    acc = resolve_account(accounts, args.account)
    conn = connect_imap(acc)
    q = args.query.lower()
    since_arg = getattr(args, "since", None)
    try:
        caps = get_server_capabilities(conn)
        has_gm_labels = "X-GM-EXT-1" in caps
        raw_folder, disp_folder = resolve_folder_name(conn, args.folder, must_exist=True)

        msgs: list[dict[str, Any]] | None = None
        server_crit = _build_server_uid_search_criteria(args.query, since=since_arg)
        used_server_search = False
        typ_sel, _ = conn.select(quote_folder(raw_folder), readonly=True)
        if typ_sel != "OK":
            raise RuntimeError(f"Ordner '{disp_folder}' konnte nicht im Lesemodus geöffnet werden.")

        cand_uids: list[str] | None = None
        if server_crit is not None:
            try:
                typ_s, s_data = conn.uid("search", None, server_crit)
                if typ_s == "OK" and s_data is not None:
                    cand_uids = [u.decode("ascii") for u in (s_data[0] or b"").split()] if s_data else []
                    used_server_search = True
            except Exception:
                cand_uids = None
        else:
            # Non-ASCII query: attempt RFC 3501 `CHARSET UTF-8` server search first, fall back cleanly on BAD/NO
            q_clean = args.query.strip()
            if q_clean and not any(ord(c) < 0x20 for c in q_clean):
                esc_u = q_clean.replace("\\", "\\\\").replace('"', '\\"')
                or_u = f'OR OR SUBJECT "{esc_u}" FROM "{esc_u}" OR TO "{esc_u}" TEXT "{esc_u}"'
                crit_u = f"(SINCE {_format_imap_since(since_arg)} {or_u})" if since_arg else f"({or_u})"
                try:
                    typ_s, s_data = conn.uid("search", "UTF-8", crit_u.encode("utf-8"))  # type: ignore[arg-type]
                    if typ_s == "OK" and s_data is not None:
                        cand_uids = [u.decode("ascii") for u in (s_data[0] or b"").split()] if s_data else []
                        used_server_search = True
                except Exception:
                    cand_uids = None

        if cand_uids is not None:
            if args.scan_limit > 0:
                cand_uids = cand_uids[-args.scan_limit:]
            fetch_spec = "(FLAGS X-GM-LABELS BODY.PEEK[])" if has_gm_labels else "(FLAGS BODY.PEEK[])"
            ordered_cands = list(reversed(cand_uids))
            batch_map = _batch_uid_fetch(conn, ordered_cands, fetch_spec, batch_size=25)
            msgs = [
                parse_message_bytes(uid, raw_folder, batch_map[uid][0], flags=batch_map[uid][1], labels=batch_map[uid][2])
                for uid in ordered_cands
                if uid in batch_map
            ]

        if msgs is None:
            msgs = fetch_messages_in_folder(
                conn, folder=args.folder, limit=args.scan_limit, since=since_arg, caps=caps, headers_only=False, must_exist=True
            )

        matched = [m for m in msgs if _message_matches_query(m, q)]
        # Fallback if server-side search missed decoded MIME headers, attachment filenames, or labels (works on non-Gmail too!)
        if not matched and used_server_search:
            fallback_msgs = fetch_messages_in_folder(
                conn, folder=args.folder, limit=min(args.scan_limit, 100), since=since_arg, caps=caps, headers_only=False, must_exist=True
            )
            matched = [m for m in fallback_msgs if _message_matches_query(m, q)]

        if args.limit > 0:
            matched = matched[: args.limit]
        if args.json:
            print(json.dumps(matched, ensure_ascii=False, indent=2))
            return 0
        print(f"=== Suche '{args.query}' in [{acc['id']}]/{args.folder}: {len(matched)} Treffer ===")
        for m in matched:
            att_str = f" [📎 {', '.join(a['filename'] for a in m['attachments'])}]" if m["attachments"] else ""
            lbl_str = f" [🏷️ {', '.join(m['labels'])}]" if m.get("labels") else ""
            print(f"- UID {m['uid']} | {m['date']} | Von: {m['from']} | Betreff: {m['subject']}{att_str}{lbl_str}")
            print(f"  Auszug: {m['snippet']}")
    finally:
        safe_logout(conn)
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    """Scan all relevant folders (All Mail or INBOX + Sent) for complete context extraction."""
    accounts = load_accounts()
    acc = resolve_account(accounts, args.account)
    conn = connect_imap(acc)
    try:
        caps = get_server_capabilities(conn)
        folders = list_imap_folders(conn)
        target_folders: list[str] = []
        all_mail = next(
            (
                f["raw"]
                for f in folders
                if "\\All" in f["flags"]
                or "alle nachrichten" in f["name"].lower()
                or "all mail" in f["name"].lower()
            ),
            None,
        )
        if all_mail:
            target_folders.append(all_mail)
        else:
            for f in folders:
                if "\\Noselect" in f["flags"] or "\\Trash" in f["flags"] or "\\Junk" in f["flags"]:
                    continue
                fname = f["name"].lower()
                if any(t in fname for t in ("trash", "papierkorb", "spam", "junk", "draft", "entwürfe")):
                    continue
                target_folders.append(f["raw"])

        seen_msg_ids: set[str] = set()
        all_messages: list[dict[str, Any]] = []
        for raw_folder in target_folders:
            msgs = fetch_messages_in_folder(
                conn, folder=raw_folder, limit=args.limit, since=args.since, caps=caps, must_exist=False
            )
            for m in msgs:
                key = m["message_id"] or f"{m['folder']}:{m['uid']}"
                if key in seen_msg_ids:
                    continue
                seen_msg_ids.add(key)
                all_messages.append(m)

        all_messages.sort(key=_message_sort_ts, reverse=True)
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(all_messages, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"{len(all_messages)} deduplizierte E-Mails nach {out_path} geschrieben.")
        elif args.json:
            print(json.dumps(all_messages, ensure_ascii=False, indent=2))
        else:
            print(
                f"=== Voll-Audit [{acc['id']}] {acc['user']} | Ordner: {', '.join(target_folders)} | "
                f"{len(all_messages)} E-Mails ==="
            )
            for m in all_messages:
                att_str = f" [📎 {', '.join(a['filename'] for a in m['attachments'])}]" if m["attachments"] else ""
                print(f"\n--- UID {m['uid']} ({m['folder']}) | {m['date']} ---")
                print(f"Von:     {m['from']}")
                print(f"An:      {m['to']}")
                print(f"Betreff: {m['subject']}{att_str}")
                print(f"Auszug:  {m['snippet']}")
    finally:
        safe_logout(conn)
    return 0


INGEST_EXTS = (".ics", ".vcs", ".pdf")
INGEST_CTYPES = ("text/calendar", "application/ics", "application/pdf")


def _slugify_stub(text: str, max_len: int = 44) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return (s[:max_len].rstrip("-") or "message")


def _is_ingest_attachment(filename: str, ctype: str) -> bool:
    fn_low = (filename or "").lower().strip()
    ct_low = (ctype or "").lower().strip()
    return fn_low.endswith(INGEST_EXTS) or ct_low in INGEST_CTYPES


def _extract_ingest_payloads(msg: email.message.Message) -> tuple[str, list[dict[str, Any]]]:
    """Extract clean plain-text body and raw bytes for .ics / .pdf attachments."""
    plain_parts: list[str] = []
    html_parts: list[str] = []
    matched_atts: list[dict[str, Any]] = []

    parts = list(msg.walk()) if msg.is_multipart() else [msg]
    for part in parts:
        if part.is_multipart():
            continue
        ctype = part.get_content_type().lower()
        cdisp = str(part.get("Content-Disposition") or "")
        raw_fn = part.get_filename()
        filename = decode_mime_header(raw_fn) if raw_fn else ""
        is_cal = ctype in ("text/calendar", "application/ics")
        eff_name = filename or ("invite.ics" if is_cal else ("document.pdf" if ctype == "application/pdf" else ""))

        if eff_name and (_is_ingest_attachment(eff_name, ctype) or ("attachment" in cdisp.lower() and _is_ingest_attachment(eff_name, ctype))):
            payload = part.get_payload(decode=True) or b""
            if payload:
                entry: dict[str, Any] = {
                    "filename": eff_name,
                    "content_type": ctype,
                    "size_bytes": len(payload),
                    "bytes": payload,
                }
                if is_cal or eff_name.lower().endswith((".ics", ".vcs")):
                    entry["ics_events"] = parse_ics_events(payload)
                matched_atts.append(entry)
            if filename or "attachment" in cdisp.lower() or is_cal:
                continue

        if ctype == "text/plain" and "attachment" not in cdisp.lower():
            payload = part.get_payload(decode=True)
            if payload is not None:
                ch = part.get_content_charset() or "utf-8"
                try:
                    plain_parts.append(payload.decode(ch, errors="replace"))
                except LookupError:
                    plain_parts.append(payload.decode("utf-8", errors="replace"))
        elif ctype == "text/html" and "attachment" not in cdisp.lower():
            payload = part.get_payload(decode=True)
            if payload is not None:
                ch = part.get_content_charset() or "utf-8"
                try:
                    html_parts.append(payload.decode(ch, errors="replace"))
                except LookupError:
                    html_parts.append(payload.decode("utf-8", errors="replace"))

    body = "\n".join(plain_parts).strip()
    if not body and html_parts:
        body = html_to_text("\n".join(html_parts))
    return body, matched_atts


def _yaml_quote(val: str) -> str:
    clean = re.sub(r"[\r\n\t]+", " ", str(val or "")).strip()
    escaped = clean.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def cmd_ingest(args: argparse.Namespace) -> int:
    """Deterministic 0-token read-only bridge from IMAP into brain/inbox/ with safe UIDVALIDITY cursor & batched FETCH."""
    accounts = load_accounts()
    if getattr(args, "all_accounts", False):
        target_accs = [a for a in accounts.values() if a.get("configured")]
        if not target_accs:
            raise RuntimeError(f"Keine konfigurierten Konten in {SECRETS_PATH} gefunden.")
    else:
        target_accs = [resolve_account(accounts, args.account)]

    brain_dir = resolve_brain_dir(explicit_root=getattr(args, "root", None), secrets_path=SECRETS_PATH)
    inbox_dir = brain_dir / "inbox"
    state_path = brain_dir / "_atlas" / "state.json"

    state_data: dict[str, Any] = {}
    if state_path.is_file():
        try:
            state_data = json.loads(state_path.read_text(encoding="utf-8"))
            if not isinstance(state_data, dict):
                state_data = {}
        except Exception:
            state_data = {}

    ingest_cursors: dict[str, Any] = dict(state_data.get("mail_ingest") or {})
    execute = bool(getattr(args, "execute", False))
    include_all = bool(getattr(args, "include_all", False))
    reset_cursor = bool(getattr(args, "reset_cursor", False))
    backfill = bool(getattr(args, "backfill", False))
    today_iso = dt.date.today().isoformat()
    ingested_items: list[dict[str, Any]] = []
    account_errors: list[dict[str, str]] = []
    scanned_total = 0

    for acc in target_accs:
        conn: imaplib.IMAP4 | None = None
        try:
            conn = connect_imap(acc)
            caps = get_server_capabilities(conn)
            has_gm_labels = "X-GM-EXT-1" in caps
            raw_folder, disp_folder = resolve_folder_name(conn, args.folder, must_exist=True)
            typ, _ = conn.select(quote_folder(raw_folder), readonly=True)
            if typ != "OK":
                raise RuntimeError(f"Ordner '{disp_folder}' konnte nicht im Lesemodus geöffnet werden.")

            cur_uv = _get_mailbox_uidvalidity(conn, raw_folder)
            cursor_key = f"{acc['id']}:{disp_folder}"
            prev_cursor = {} if reset_cursor else dict(ingest_cursors.get(cursor_key) or {})
            prev_uv = str(prev_cursor.get("uidvalidity") or "")
            last_uid = int(prev_cursor.get("last_uid") or 0) if prev_uv == cur_uv else 0
            seen_ids: list[str] = list(prev_cursor.get("seen_message_ids") or [])
            seen_set = set(seen_ids)

            crit_parts: list[str] = []
            if getattr(args, "since", None):
                crit_parts.append(f"SINCE {_format_imap_since(args.since)}")
            search_str = "(" + " ".join(crit_parts) + ")" if crit_parts else "ALL"
            typ_s, s_data = conn.uid("search", None, search_str)
            all_uids_int = sorted(
                int(u.decode("ascii"))
                for u in ((s_data[0] or b"").split() if (typ_s == "OK" and s_data) else [])
                if u.decode("ascii", errors="ignore").isdigit()
            )
            new_uids = list(all_uids_int) if (backfill or reset_cursor) else [u for u in all_uids_int if u > last_uid]
            if args.limit > 0:
                new_uids = new_uids[: args.limit]

            hdr_spec = (
                f"(FLAGS X-GM-LABELS BODY.PEEK[HEADER.FIELDS ({HEADER_PEEK_FIELDS})])"
                if has_gm_labels
                else f"(FLAGS BODY.PEEK[HEADER.FIELDS ({HEADER_PEEK_FIELDS})])"
            )
            full_spec = "(FLAGS X-GM-LABELS BODY.PEEK[])" if has_gm_labels else "(FLAGS BODY.PEEK[])"

            # Batch-fetch headers first in 40er chunks to pre-filter without N+1 roundtrips
            hdr_map = _batch_uid_fetch(conn, [str(u) for u in new_uids], hdr_spec, batch_size=40)
            failed_uids: list[int] = []
            body_cand_uids: list[int] = []
            scanned_uids: list[int] = []

            for uid_num in new_uids:
                uid_str = str(uid_num)
                scanned_total += 1
                hdr_entry = hdr_map.get(uid_str)
                if not hdr_entry:
                    failed_uids.append(uid_num)
                    continue
                hdr_bytes = hdr_entry[0]
                try:
                    hdr_msg = email.message_from_bytes(hdr_bytes)
                    msg_id = decode_mime_header(hdr_msg.get("Message-ID")).strip()
                    ctype_top = hdr_msg.get_content_type().lower()
                except Exception:
                    failed_uids.append(uid_num)
                    continue

                if msg_id and msg_id in seen_set:
                    scanned_uids.append(uid_num)
                    continue

                # Fast header pre-filter: plain/html non-multipart messages cannot hold .ics/.pdf attachments
                can_have_att = (
                    ctype_top.startswith("multipart/")
                    or ctype_top in INGEST_CTYPES
                    or include_all
                )
                if not can_have_att:
                    scanned_uids.append(uid_num)
                    continue
                body_cand_uids.append(uid_num)

            # Batch-fetch full bodies only for candidates in 25er chunks
            body_map = _batch_uid_fetch(conn, [str(u) for u in body_cand_uids], full_spec, batch_size=25)
            for uid_num in body_cand_uids:
                uid_str = str(uid_num)
                body_entry = body_map.get(uid_str)
                if not body_entry:
                    failed_uids.append(uid_num)
                    continue
                full_bytes, _f2, lbls = body_entry
                try:
                    full_msg = email.message_from_bytes(full_bytes)
                    msg_id = decode_mime_header(full_msg.get("Message-ID")).strip()
                    subject = decode_mime_header(full_msg.get("Subject")) or "(No Subject)"
                    from_hdr = decode_mime_header(full_msg.get("From")) or "(Unknown Sender)"
                    to_hdr = decode_mime_header(full_msg.get("To"))
                    date_hdr = decode_mime_header(full_msg.get("Date"))
                    parsed_dt: dt.datetime | None = None
                    if date_hdr:
                        try:
                            parsed_dt = email.utils.parsedate_to_datetime(date_hdr)
                        except Exception:
                            parsed_dt = None
                    msg_date_iso = parsed_dt.date().isoformat() if parsed_dt else today_iso
                    full_iso_dt = parsed_dt.isoformat() if parsed_dt else date_hdr

                    body_txt, atts = _extract_ingest_payloads(full_msg)
                    if not atts and not include_all:
                        scanned_uids.append(uid_num)
                        continue

                    slug = _slugify_stub(subject)
                    stub_name = f"{msg_date_iso}_mail_{acc['id']}_{uid_str}_{slug}.md"
                    stub_rel = f"inbox/{stub_name}"
                    if backfill and (inbox_dir / stub_name).exists():
                        scanned_uids.append(uid_num)
                        continue
                    saved_files_rel: list[str] = []
                    saved_att_Links: list[str] = []
                    ics_summaries: list[str] = []

                    if execute:
                        inbox_dir.mkdir(parents=True, exist_ok=True)

                    used_att_names: set[str] = set()
                    for idx_a, att in enumerate(atts):
                        safe_fn = sanitize_attachment_filename(
                            att["filename"], fallback=f"att_{idx_a + 1}", allow_spaces=False
                        )
                        base_out_fn = f"{msg_date_iso}_{acc['id']}_{uid_str}_{safe_fn}"
                        out_target = _unique_attachment_path(inbox_dir, base_out_fn, reserved=used_att_names)
                        out_fn = out_target.name
                        out_rel = f"inbox/{out_fn}"
                        saved_files_rel.append(out_rel)
                        saved_att_Links.append(f"- [{out_fn}]({out_fn}) (`{att['content_type']}`, {att['size_bytes']} bytes)")
                        if execute:
                            if out_target.resolve().parent != inbox_dir.resolve():
                                raise RuntimeError(f"Unsafe attachment path rejected: {att['filename']!r}")
                            out_target.write_bytes(att["bytes"])
                        for ev in att.get("ics_events") or []:
                            ev_sum = ev.get("summary") or "Calendar Event"
                            ev_dt = ev.get("dtstart") or ""
                            ev_end = f" -> {ev['dtend']}" if ev.get("dtend") else ""
                            ev_loc = f" @ {ev['location']}" if ev.get("location") else ""
                            ics_summaries.append(f"- **Event:** {ev_sum} (`{ev_dt}{ev_end}`{ev_loc})")

                    from_short = re.sub(r"<[^>]+>", "", from_hdr).strip().strip('"') or from_hdr
                    sum_raw = f"Mail ({from_short[:30]}): {subject}"[:115]
                    imap_uri = f"imap://{acc['id']}/{disp_folder};uidvalidity={cur_uv};uid={uid_str}"
                    sources_list = [imap_uri]
                    if msg_id:
                        sources_list.append(msg_id if msg_id.startswith("<") else f"msgid:{msg_id}")
                    sources_list.extend(saved_files_rel)

                    fm_lines = [
                        "---",
                        f"summary: {_yaml_quote(sum_raw)}",
                        "tags: [mail]",
                        f"verified: {today_iso}",
                        "sources:",
                    ]
                    for s_item in sources_list:
                        fm_lines.append(f"  - {_yaml_quote(s_item)}")
                    fm_lines.append("---")

                    body_clean_inv = _INVISIBLE_UNICODE_RX.sub(" ", body_txt)
                    snippet_clean = re.sub(r"\s+", " ", body_clean_inv).strip()[:600]
                    md_lines = fm_lines + [
                        f"# Mail Ingest: {subject}",
                        "",
                        f"Stand: {today_iso}. Deterministically ingested via `atlas.py mail ingest` (read-only `BODY.PEEK`, 0 LLM tokens).",
                        "",
                        "## Provenance",
                        "",
                        f"- **Account / Folder:** `{acc['id']}` / `{disp_folder}` (`UID {uid_str}`, `UIDVALIDITY {cur_uv}`)",
                        f"- **From:** {from_hdr}",
                        f"- **To:** {to_hdr or '—'}",
                        f"- **Date:** {full_iso_dt or '—'}",
                        f"- **Message-ID:** `{msg_id or '—'}`",
                    ]
                    if lbls:
                        md_lines.append(f"- **Labels:** {', '.join(lbls)}")
                    if saved_att_Links:
                        md_lines += ["", "## Saved Attachments", ""] + saved_att_Links
                    if ics_summaries:
                        md_lines += ["", "## Calendar Invite (`.ics`) Summary", ""] + ics_summaries
                    if snippet_clean:
                        md_lines += ["", "## Body Excerpt", "", snippet_clean]

                    if execute:
                        (inbox_dir / stub_name).write_text("\n".join(md_lines) + "\n", encoding="utf-8")
                        if msg_id:
                            seen_ids.append(msg_id)
                            seen_set.add(msg_id)

                    scanned_uids.append(uid_num)
                    ingested_items.append({
                        "account": acc["id"],
                        "folder": disp_folder,
                        "uid": uid_str,
                        "uidvalidity": cur_uv,
                        "message_id": msg_id,
                        "subject": subject,
                        "from": from_hdr,
                        "date": msg_date_iso,
                        "stub": stub_rel,
                        "attachments": saved_files_rel,
                        "ics_events_count": len(ics_summaries),
                    })
                except Exception:
                    failed_uids.append(uid_num)
                    continue

            # Advance cursor ONLY up to `min(failed_uids) - 1` so transiently failed UIDs are retried next run!
            if failed_uids:
                safe_cap = min(failed_uids) - 1
                ok_below = [u for u in scanned_uids if u <= safe_cap]
                max_processed_uid = max(last_uid, max(ok_below) if ok_below else last_uid)
                if reset_cursor:
                    max_processed_uid = max(ok_below) if ok_below else 0
            else:
                ok_max = max(scanned_uids) if scanned_uids else (0 if reset_cursor else last_uid)
                max_processed_uid = max(last_uid, ok_max) if not reset_cursor else ok_max

            if execute and (max_processed_uid != last_uid or prev_uv != cur_uv or reset_cursor):
                ingest_cursors[cursor_key] = {
                    "uidvalidity": cur_uv,
                    "last_uid": max_processed_uid,
                    "seen_message_ids": seen_ids[-500:],
                    "updated": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
                }
        except Exception as exc:
            account_errors.append({"account": acc["id"], "error": str(exc)})
            if not getattr(args, "all_accounts", False):
                raise
        finally:
            safe_logout(conn)

    if execute and ingest_cursors:
        state_path.parent.mkdir(parents=True, exist_ok=True)

        def _commit_state() -> None:
            fresh_st: dict[str, Any] = {}
            if state_path.is_file():
                try:
                    loaded = json.loads(state_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        fresh_st = loaded
                except Exception:
                    fresh_st = {}
            merged_cursors = dict(fresh_st.get("mail_ingest") or {})
            merged_cursors.update(ingest_cursors)
            fresh_st["mail_ingest"] = merged_cursors
            tmp_st = state_path.with_name(f"state.json.{os.getpid()}.tmp")
            tmp_st.write_text(json.dumps(fresh_st, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(tmp_st, state_path)

        try:
            from atlas_lib import cal_engine as _ce  # type: ignore[import-not-found]
            with _ce.brain_write_lock(str(brain_dir)):
                _commit_state()
        except Exception:
            _commit_state()

    if getattr(args, "json", False):
        print(json.dumps({
            "status": "APPLIED" if execute else "DRY_RUN",
            "scanned_new_uids": scanned_total,
            "ingested_count": len(ingested_items),
            "items": ingested_items,
            "errors": account_errors,
        }, ensure_ascii=False, indent=2))
        return 0

    mode_lbl = "applied" if execute else "dry-run"
    print(f"mail ingest ({mode_lbl}): scanned {scanned_total} new UID(s), {len(ingested_items)} item(s) {'saved to' if execute else 'ready for'} brain/inbox/.")
    for it in ingested_items:
        atts_s = f" + {len(it['attachments'])} attachment(s) ({', '.join(Path(x).name for x in it['attachments'])})" if it["attachments"] else ""
        print(f"  - [{it['account']}] UID {it['uid']} '{it['subject']}' -> {it['stub']}{atts_s}")
    for err in account_errors:
        print(f"  ! [{err['account']}] Fehler: {err['error']}", file=sys.stderr)
    if not execute and ingested_items:
        print("Dry run. Add --execute to save files into brain/inbox/ and advance state.json cursor.")
    return 0


_THREAD_PREFIX_RX = re.compile(
    r"^(?:\s*(?:re|fwd?|aw|wg|sv|antwort|weiterleitung)\s*(?:\[\d+\])?\s*:\s*)+",
    re.I,
)
_MSG_ID_TOKEN_RX = re.compile(r"<[^<>\s]+>")


def normalize_thread_subject(subject: str) -> str:
    """Strip repeated reply/forward prefixes (`Re:`, `AW:`, `Fwd:`, `WG:`) and normalize whitespace."""
    s = str(subject or "").strip()
    while True:
        if s.lower().startswith("[fwd:") and s.endswith("]"):
            s = s[5:-1].strip()
            continue
        stripped = _THREAD_PREFIX_RX.sub("", s).strip()
        if stripped == s:
            break
        s = stripped
    return re.sub(r"\s+", " ", s).strip().lower()


def _extract_message_id_tokens(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [tok.lower() for tok in _MSG_ID_TOKEN_RX.findall(str(raw))]


def _compact_sender(raw_from: str) -> str:
    s = str(raw_from or "").strip()
    if "<" in s and ">" in s:
        name = s.split("<", 1)[0].strip().strip('"\'')
        if name:
            return name
        return s.split("<", 1)[1].split(">", 1)[0].strip()
    return s or "(Unbekannt)"


def group_messages_into_threads(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group email headers into compact threads via `Message-ID`/`In-Reply-To`/`References` + normalized subject fallback."""
    n = len(messages)
    if n == 0:
        return []
    parent = list(range(n))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    id_owner: dict[str, int] = {}
    subj_owner: dict[str, int] = {}
    for idx, m in enumerate(messages):
        tokens: list[str] = []
        for fld in ("message_id", "in_reply_to", "references"):
            tokens.extend(_extract_message_id_tokens(m.get(fld)))
        for tok in tokens:
            if tok in id_owner:
                _union(idx, id_owner[tok])
            else:
                id_owner[tok] = idx

    # Fallback: merge messages sharing identical non-trivial normalized subject
    for idx, m in enumerate(messages):
        ns = normalize_thread_subject(m.get("subject", ""))
        if len(ns) >= 4 and ns not in ("(kein betreff)", "(no subject)"):
            if ns in subj_owner:
                _union(idx, subj_owner[ns])
            else:
                subj_owner[ns] = idx

    buckets: dict[int, list[dict[str, Any]]] = {}
    for idx, m in enumerate(messages):
        buckets.setdefault(_find(idx), []).append(m)

    threads: list[dict[str, Any]] = []
    for grp in buckets.values():
        grp_sorted = sorted(grp, key=_message_sort_ts)
        latest = grp_sorted[-1]
        earliest = grp_sorted[0]
        clean_subj = _THREAD_PREFIX_RX.sub("", str(latest.get("subject") or earliest.get("subject") or "")).strip()
        if not clean_subj:
            clean_subj = str(latest.get("subject") or "(Kein Betreff)")
        participants: list[str] = []
        for gm in grp_sorted:
            p_name = _compact_sender(gm.get("from", ""))
            if p_name not in participants:
                participants.append(p_name)
        unread_cnt = sum(1 for gm in grp_sorted if "\\Seen" not in (gm.get("flags") or []))
        flagged_cnt = sum(1 for gm in grp_sorted if "\\Flagged" in (gm.get("flags") or []))
        accounts_set = list(dict.fromkeys(str(gm.get("account") or "") for gm in grp_sorted if gm.get("account")))
        folders_set = list(dict.fromkeys(str(gm.get("folder") or "") for gm in grp_sorted if gm.get("folder")))
        first_ids = _extract_message_id_tokens(earliest.get("message_id"))
        thread_id = first_ids[0] if first_ids else f"subj:{hashlib.sha256(normalize_thread_subject(clean_subj).encode('utf-8')).hexdigest()[:12]}"
        threads.append(
            {
                "thread_id": thread_id,
                "subject": clean_subj,
                "count": len(grp_sorted),
                "unread_count": unread_cnt,
                "flagged_count": flagged_cnt,
                "participants": participants,
                "earliest_date": earliest.get("date", ""),
                "latest_date": latest.get("date", ""),
                "latest_uid": str(latest.get("uid") or ""),
                "uids": [str(gm.get("uid") or "") for gm in grp_sorted],
                "accounts": accounts_set,
                "folders": folders_set,
                "latest_ts": _message_sort_ts(latest),
                "messages": [
                    {
                        "uid": str(gm.get("uid") or ""),
                        "account": str(gm.get("account") or ""),
                        "folder": str(gm.get("folder") or ""),
                        "date": gm.get("date", ""),
                        "from": gm.get("from", ""),
                        "subject": gm.get("subject", ""),
                        "unread": "\\Seen" not in (gm.get("flags") or []),
                        "message_id": gm.get("message_id", ""),
                    }
                    for gm in grp_sorted
                ],
            }
        )

    threads.sort(key=lambda th: th["latest_ts"], reverse=True)
    for th in threads:
        th.pop("latest_ts", None)
    return threads


def cmd_digest(args: argparse.Namespace) -> int:
    """Compact thread-grouped mail digest across one or all accounts (60-80% fewer tokens than flat list)."""
    accounts = load_accounts()
    if getattr(args, "all_accounts", False):
        target_accounts = [a for a in accounts.values() if a.get("configured")]
        if not target_accounts:
            raise RuntimeError("Kein vollständig konfiguriertes E-Mail-Konto gefunden.")
    else:
        target_accounts = [resolve_account(accounts, getattr(args, "account", None))]

    since_iso = _resolve_since_iso(getattr(args, "since", None))
    all_messages: list[dict[str, Any]] = []
    account_errors: list[dict[str, str]] = []

    for acc in target_accounts:
        conn = None
        try:
            conn = connect_imap(acc)
            caps = get_server_capabilities(conn)
            msgs = fetch_messages_in_folder(
                conn,
                args.folder,
                limit=args.limit,
                since=since_iso,
                unread_only=bool(getattr(args, "unread", False)),
                flagged_only=bool(getattr(args, "flagged", False)),
                caps=caps,
                headers_only=True,
                must_exist=not bool(getattr(args, "all_accounts", False)),
            )
            for m in msgs:
                m["account"] = acc["id"]
                all_messages.append(m)
        except Exception as exc:
            account_errors.append({"account": acc["id"], "error": str(exc)})
            if not getattr(args, "all_accounts", False):
                raise
        finally:
            safe_logout(conn)

    threads = group_messages_into_threads(all_messages)
    payload = {
        "total_messages": len(all_messages),
        "thread_count": len(threads),
        "since": since_iso or "",
        "folder": args.folder,
        "threads": threads,
        "errors": account_errors,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    acct_lbl = "alle Konten" if getattr(args, "all_accounts", False) else target_accounts[0]["id"]
    since_lbl = f" seit {since_iso}" if since_iso else ""
    print(f"=== Mail-Digest [{acct_lbl}]/{args.folder}{since_lbl}: {len(threads)} Thread(s) aus {len(all_messages)} Mail(s) ===")
    if not threads:
        print("  (keine passenden Nachrichten)")
    for th in threads:
        date_s = str(th["latest_date"])[:16].replace("T", " ")
        unread_tag = f" · {th['unread_count']} UNSEEN" if th["unread_count"] else ""
        flag_tag = " ★" if th["flagged_count"] else ""
        acct_tag = f" [{','.join(th['accounts'])}]" if len(target_accounts) > 1 and th["accounts"] else ""
        part_s = ", ".join(th["participants"][:3]) + ("…" if len(th["participants"]) > 3 else "")
        uid_s = ",".join(th["uids"][-4:]) if len(th["uids"]) <= 4 else f"…,{','.join(th['uids'][-3:])}"
        print(f"- [{th['count']}x{unread_tag}]{flag_tag}{acct_tag} {date_s} | {part_s} | {th['subject']} (UIDs: {uid_s})")
    for err in account_errors:
        print(f"  ! [{err['account']}] Fehler: {err['error']}", file=sys.stderr)
    return 0


def _parse_ics_for_triage(ics_bytes: bytes, tz_name: str = "") -> list[dict[str, Any]]:
    """Parse `.ics` VEVENTs into normalized local date + start/end minute windows for deterministic FreeBusy checks."""
    text = ics_bytes.decode("utf-8", errors="replace")
    out: list[dict[str, Any]] = []
    try:
        from atlas_lib import caldav_provider as _cp  # type: ignore[import-not-found]
        from atlas_lib import cal_sync as _cs  # type: ignore[import-not-found]

        tzinfo = _cs._get_tzinfo(tz_name)
        vevs = _cp.parse_ics_vevents(text)
        for vev in vevs:
            props = vev.get("props") or {}
            vtz = vev.get("vtz_offsets") or {}
            ds_pair = props.get("DTSTART")
            if not ds_pair:
                continue
            s_val, is_all_day = _cp._parse_ics_datetime(ds_pair[1], ds_pair[0], vtz_offsets=vtz)
            if s_val is None:
                continue
            de_pair = props.get("DTEND")
            du_pair = props.get("DURATION")
            e_val = None
            if de_pair:
                e_val, _ = _cp._parse_ics_datetime(de_pair[1], de_pair[0], vtz_offsets=vtz)
            elif du_pair:
                td = _cp._parse_ics_duration(du_pair[1])
                if td is not None:
                    e_val = s_val + td
            sum_pair = props.get("SUMMARY")
            loc_pair = props.get("LOCATION")
            uid_pair = props.get("UID")
            org_pair = props.get("ORGANIZER")
            summary = re.sub(r"[\r\n]+", " ", _cp._ics_unescape(sum_pair[1])).strip() if sum_pair else "(Ohne Titel)"
            location = re.sub(r"[\r\n]+", " ", _cp._ics_unescape(loc_pair[1])).strip() if loc_pair else ""
            uid_s = uid_pair[1].strip() if uid_pair else ""
            organizer = _cp._extract_mailto(org_pair[1]) if org_pair else ""

            if is_all_day or not isinstance(s_val, dt.datetime):
                sd = s_val.date() if isinstance(s_val, dt.datetime) else s_val
                if isinstance(e_val, dt.datetime):
                    ed = (e_val.date() - dt.timedelta(days=1)) if e_val.date() > sd else sd
                elif isinstance(e_val, dt.date):
                    ed = (e_val - dt.timedelta(days=1)) if e_val > sd else sd
                else:
                    ed = sd
                out.append({
                    "summary": summary,
                    "location": location,
                    "uid": uid_s,
                    "organizer": organizer,
                    "start_date": sd.isoformat(),
                    "end_date": ed.isoformat(),
                    "all_day": True,
                    "time": "ganztägig",
                    "start_min": 0,
                    "end_min": 24 * 60,
                })
            else:
                s_loc = s_val.astimezone(tzinfo) if s_val.tzinfo else s_val.replace(tzinfo=tzinfo)
                if isinstance(e_val, dt.datetime):
                    e_loc = e_val.astimezone(tzinfo) if e_val.tzinfo else e_val.replace(tzinfo=tzinfo)
                else:
                    e_loc = s_loc + dt.timedelta(hours=1)
                if e_loc <= s_loc:
                    e_loc = s_loc + dt.timedelta(minutes=30)
                s_min = s_loc.hour * 60 + s_loc.minute
                e_min = (e_loc.hour * 60 + e_loc.minute) if e_loc.date() == s_loc.date() else 24 * 60
                time_s = f"{s_loc.strftime('%H:%M')}-{e_loc.strftime('%H:%M')}"
                out.append({
                    "summary": summary,
                    "location": location,
                    "uid": uid_s,
                    "organizer": organizer,
                    "start_date": s_loc.date().isoformat(),
                    "end_date": e_loc.date().isoformat(),
                    "all_day": False,
                    "time": time_s,
                    "start_min": s_min,
                    "end_min": max(e_min, s_min + 15),
                })
        return out
    except Exception:
        pass

    # Standalone fallback via parse_ics_events()
    for ev in parse_ics_events(ics_bytes):
        ds = str(ev.get("dtstart") or "")
        m_d = re.match(r"^(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2}))?", ds)
        if not m_d:
            continue
        sd_iso = f"{m_d.group(1)}-{m_d.group(2)}-{m_d.group(3)}"
        if m_d.group(4) and m_d.group(5):
            sm = int(m_d.group(4)) * 60 + int(m_d.group(5))
            em = min(24 * 60, sm + 60)
            de = str(ev.get("dtend") or "")
            m_e = re.match(r"^\d{8}T(\d{2})(\d{2})", de)
            if m_e:
                cand_em = int(m_e.group(1)) * 60 + int(m_e.group(2))
                if cand_em > sm:
                    em = cand_em
            time_s = f"{sm // 60:02d}:{sm % 60:02d}-{em // 60:02d}:{em % 60:02d}"
            out.append({
                "summary": ev.get("summary") or "(Ohne Titel)",
                "location": ev.get("location") or "",
                "uid": ev.get("uid") or "",
                "organizer": "",
                "start_date": sd_iso,
                "end_date": sd_iso,
                "all_day": False,
                "time": time_s,
                "start_min": sm,
                "end_min": em,
            })
        else:
            out.append({
                "summary": ev.get("summary") or "(Ohne Titel)",
                "location": ev.get("location") or "",
                "uid": ev.get("uid") or "",
                "organizer": "",
                "start_date": sd_iso,
                "end_date": sd_iso,
                "all_day": True,
                "time": "ganztägig",
                "start_min": 0,
                "end_min": 24 * 60,
            })
    return out


def _hm_to_min(hm: str) -> int:
    try:
        h, m = str(hm).split(":", 1)
        return int(h) * 60 + int(m)
    except Exception:
        return 0


def triage_inbox_invites(
    brain: str | Path,
    days: int = 14,
    today: dt.date | None = None,
    use_remote: bool = False,
) -> dict[str, Any]:
    """Deterministic 0-token Mail->Calendar triage: check `.ics`/inbox stubs against `cal_sync.compute_freebusy()`."""
    brain_p = Path(brain)
    inbox_dir = brain_p / "inbox"
    ref_today = today or dt.date.today()
    win_days = max(1, min(30, int(days or 14)))
    win_end = ref_today + dt.timedelta(days=win_days - 1)

    tz_name = ""
    fb_by_day: dict[str, list[dict[str, str]]] = {}
    try:
        from atlas_lib import cal_sync as _cs  # type: ignore[import-not-found]

        cfg = _cs.load_sync_config(str(brain_p)) or {}
        tz_name = str(cfg.get("timezone") or "")
        fb = _cs.compute_freebusy(
            str(brain_p),
            days=win_days,
            start_date_iso=ref_today.isoformat(),
            work_start_hour=0,
            work_end_hour=24,
            use_remote=use_remote,
        )
        for day_obj in (fb.get("days") or []):
            fb_by_day[str(day_obj["date"])] = list(day_obj.get("busy") or [])
    except Exception:
        fb_by_day = {}

    # Also build human-readable event titles per day from local calendar files for rich collision messages
    titles_by_day: dict[str, list[tuple[int, int, str]]] = {}
    try:
        from atlas_lib import cal_engine as _ce  # type: ignore[import-not-found]

        all_items, _undated, _excl = _ce._collect_brain_calendar_items(str(brain_p), today=ref_today)
        for it in all_items:
            if it.get("status") != "open" or it.get("freebusy") is False:
                continue
            k = str(it.get("kind") or "")
            if k in ("todo", "deadline", "goal", "birthday") and not it.get("time"):
                continue
            s_iso = str(it.get("start") or "")
            e_iso = str(it.get("end") or s_iso)
            try:
                sd = dt.date.fromisoformat(s_iso[:10])
                ed = dt.date.fromisoformat(e_iso[:10])
            except ValueError:
                continue
            if ed < ref_today or sd > win_end:
                continue
            t_str = str(it.get("time") or "")
            if t_str:
                m_t = re.match(r"^(\d{1,2}):(\d{2})(?:-(\d{1,2}):(\d{2}))?$", t_str)
                if m_t:
                    sm = int(m_t.group(1)) * 60 + int(m_t.group(2))
                    em = (int(m_t.group(3)) * 60 + int(m_t.group(4))) if m_t.group(3) else (sm + 60)
                    if em <= sm:
                        em = 24 * 60
                    titles_by_day.setdefault(s_iso, []).append((sm, em, f"{t_str} {it.get('what', '')}".strip()))
            elif k == "blocked":
                cur = max(sd, ref_today)
                while cur <= min(ed, win_end):
                    titles_by_day.setdefault(cur.isoformat(), []).append((0, 24 * 60, f"[blocked] {it.get('what', '')}".strip()))
                    cur += dt.timedelta(days=1)
    except Exception:
        pass

    invites: list[dict[str, Any]] = []
    scanned_files = 0
    if not inbox_dir.is_dir():
        return {
            "today": ref_today.isoformat(),
            "days": win_days,
            "scanned_files": 0,
            "invites_count": 0,
            "conflicts_count": 0,
            "free_count": 0,
            "invites": [],
        }

    # Map `.ics` files referenced by mail-ingest `.md` stubs for provenance enrichment
    stub_for_ics: dict[str, dict[str, str]] = {}
    for md_p in sorted(inbox_dir.glob("*.md")):
        if md_p.name.lower() == "readme.md":
            continue
        try:
            txt = md_p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        meta_stub = {"stub": f"inbox/{md_p.name}", "mail_from": "", "mail_subject": "", "uid": ""}
        m_sub = re.search(r"(?m)^#\s+(.+)$", txt)
        if m_sub:
            meta_stub["mail_subject"] = m_sub.group(1).strip()
        m_frm = re.search(r"(?im)\*\*Von:\*\*\s*(.+)$", txt)
        if m_frm:
            meta_stub["mail_from"] = m_frm.group(1).strip()
        m_uid = re.search(r"uid=(\d+)", txt)
        if m_uid:
            meta_stub["uid"] = m_uid.group(1)
        for m_ics in re.finditer(r"([A-Za-z0-9._-]+\.ics)\b", txt):
            stub_for_ics[m_ics.group(1)] = meta_stub

    for ics_p in sorted(inbox_dir.glob("*.ics")):
        scanned_files += 1
        try:
            raw_b = ics_p.read_bytes()
        except OSError:
            continue
        stub_meta = stub_for_ics.get(ics_p.name, {})
        for ev in _parse_ics_for_triage(raw_b, tz_name=tz_name):
            try:
                ev_sd = dt.date.fromisoformat(ev["start_date"])
                ev_ed = dt.date.fromisoformat(ev["end_date"])
            except ValueError:
                continue
            if ev_ed < ref_today or ev_sd > win_end:
                continue

            collisions: list[str] = []
            for busy_slot in fb_by_day.get(ev["start_date"], []):
                bs = _hm_to_min(busy_slot["start"])
                be = _hm_to_min(busy_slot["end"])
                if ev["all_day"] or (ev["start_min"] < be and bs < ev["end_min"]):
                    # Find matching human-readable title if available
                    matched_lbls = [
                        lbl for t_s, t_e, lbl in titles_by_day.get(ev["start_date"], [])
                        if ev["all_day"] or (ev["start_min"] < t_e and t_s < ev["end_min"])
                    ]
                    if matched_lbls:
                        for ml in matched_lbls:
                            if ml not in collisions:
                                collisions.append(ml)
                    else:
                        slot_lbl = f"{busy_slot['start']}-{busy_slot['end']}"
                        if slot_lbl not in collisions:
                            collisions.append(slot_lbl)

            has_conflict = bool(collisions)
            options = ["ablehnen", "annehmen", "eintragen"] if has_conflict else ["annehmen", "eintragen", "ablehnen"]
            if has_conflict:
                one_liner = (
                    f"⚠️ KONFLIKT: {ev['start_date']} {ev['time']} '{ev['summary']}' "
                    f"kollidiert mit {'; '.join(collisions[:3])} — Optionen: [{' | '.join(options)}]"
                )
            else:
                one_liner = (
                    f"✅ FREI: {ev['start_date']} {ev['time']} '{ev['summary']}' "
                    f"(keine Kollision) — Optionen: [{' | '.join(options)}]"
                )

            invites.append({
                "file": f"inbox/{ics_p.name}",
                "stub": stub_meta.get("stub", ""),
                "mail_from": stub_meta.get("mail_from", ""),
                "mail_uid": stub_meta.get("uid", ""),
                "uid": ev["uid"],
                "summary": ev["summary"],
                "location": ev["location"],
                "organizer": ev["organizer"],
                "start_date": ev["start_date"],
                "end_date": ev["end_date"],
                "time": ev["time"],
                "all_day": ev["all_day"],
                "conflict": has_conflict,
                "collisions": collisions,
                "options": options,
                "line": one_liner,
            })

    invites.sort(key=lambda x: (x["start_date"], x["time"], x["summary"]))
    conflicts_cnt = sum(1 for iv in invites if iv["conflict"])
    return {
        "today": ref_today.isoformat(),
        "days": win_days,
        "scanned_files": scanned_files,
        "invites_count": len(invites),
        "conflicts_count": conflicts_cnt,
        "free_count": len(invites) - conflicts_cnt,
        "invites": invites,
    }


def cmd_triage(args: argparse.Namespace) -> int:
    """Scan `brain/inbox/` for `.ics` invites & check deterministically against `cal_sync.compute_freebusy()`."""
    root_dir = Path(args.root).resolve() if getattr(args, "root", None) else SECRETS_PATH.parent.parent.parent
    brain_dir = root_dir / "brain"
    res = triage_inbox_invites(
        brain_dir,
        days=getattr(args, "days", 14),
        use_remote=bool(getattr(args, "remote", False)),
    )
    if getattr(args, "json", False):
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    print(
        f"=== Mail→Calendar Triage ({res['days']}d ab {res['today']}): "
        f"{res['invites_count']} Einladung(en) ({res['conflicts_count']} Konflikt(e), {res['free_count']} frei) ==="
    )
    if not res["invites"]:
        print("  (keine offenen .ics-Einladungen im Zeitfenster in brain/inbox/)")
    for iv in res["invites"]:
        print(f"- {iv['line']} [{iv['file']}]")
    return 0


def cmd_move(args: argparse.Namespace) -> int:
    """Move message(s) by UID to target_folder via RFC 6851 MOVE or safe fallback."""
    accounts = load_accounts()
    acc = resolve_account(accounts, args.account)
    uids = normalize_uids(args.uids)
    conn = connect_imap(acc)
    try:
        caps = get_server_capabilities(conn)
        folders = list_imap_folders(conn)
        raw_source, disp_source = resolve_folder_name(conn, args.folder, folders_cache=folders, must_exist=True)
        raw_target, disp_target = resolve_folder_name(
            conn,
            args.target_folder,
            folders_cache=folders,
            must_exist=not args.create_folder,
        )
        if raw_source == raw_target:
            raise RuntimeError(f"Quellordner und target_folder ('{disp_target}') sind identisch.")

        uv_ok, _uv_act = enforce_uidvalidity_guard(
            conn, raw_source, getattr(args, "expect_uidvalidity", None), json_mode=args.json
        )
        if not uv_ok:
            return 3

        previews = fetch_uid_previews(conn, raw_source, uids, caps=caps)
        move_proto = "RFC 6851 UID MOVE" if "MOVE" in caps else "RFC 3501 COPY + STORE (\\Deleted) + EXPUNGE"
        details = f"Verschiebe {len(uids)} E-Mail(s) von '{disp_source}' -> target_folder '{disp_target}' ({move_proto})"

        if not enforce_write_safety_gate(
            acc,
            action_title="MOVE (E-Mails umsortieren / verschieben)",
            action_details=details,
            previews=previews,
            dry_run=args.dry_run,
            assume_yes=args.yes,
            json_mode=args.json,
            interactive=getattr(args, "interactive", False),
            allow_bulk=getattr(args, "allow_bulk", False),
        ):
            return 0 if args.dry_run else 2

        if args.create_folder and not any(f["raw"] == raw_target for f in folders):
            typ, create_data = conn.create(quote_folder(raw_target))
            if typ != "OK":
                raise RuntimeError(f"Konnte target_folder '{disp_target}' nicht anlegen: {create_data}")

        res = execute_imap_move(conn, raw_source, raw_target, uids, caps=caps)
        res["status"] = "MOVED"
        res["affected_messages"] = previews
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(
                f"✅ {len(uids)} E-Mail(s) erfolgreich von '{disp_source}' nach '{disp_target}' "
                f"verschoben ({res['method']})."
            )
        return 0
    finally:
        safe_logout(conn)


def cmd_copy(args: argparse.Namespace) -> int:
    """Copy message(s) by UID to target_folder via RFC 3501 UID COPY."""
    accounts = load_accounts()
    acc = resolve_account(accounts, args.account)
    uids = normalize_uids(args.uids)
    conn = connect_imap(acc)
    try:
        caps = get_server_capabilities(conn)
        folders = list_imap_folders(conn)
        raw_source, disp_source = resolve_folder_name(conn, args.folder, folders_cache=folders, must_exist=True)
        raw_target, disp_target = resolve_folder_name(conn, args.target_folder, folders_cache=folders, must_exist=True)

        uv_ok, _uv_act = enforce_uidvalidity_guard(
            conn, raw_source, getattr(args, "expect_uidvalidity", None), json_mode=args.json
        )
        if not uv_ok:
            return 3

        previews = fetch_uid_previews(conn, raw_source, uids, caps=caps)
        details = f"Kopiere {len(uids)} E-Mail(s) von '{disp_source}' -> target_folder '{disp_target}' (RFC 3501 UID COPY)"

        if not enforce_write_safety_gate(
            acc,
            action_title="COPY (E-Mails kopieren)",
            action_details=details,
            previews=previews,
            dry_run=args.dry_run,
            assume_yes=args.yes,
            json_mode=args.json,
            interactive=getattr(args, "interactive", False),
            allow_bulk=getattr(args, "allow_bulk", False),
        ):
            return 0 if args.dry_run else 2

        typ, _ = conn.select(quote_folder(raw_source), readonly=False)
        if typ != "OK":
            raise RuntimeError(f"Ordner '{disp_source}' konnte nicht geöffnet werden.")

        uid_set = ",".join(uids)
        typ, copy_data = conn.uid("COPY", uid_set, quote_folder(raw_target))
        if typ != "OK":
            raise RuntimeError(f"IMAP COPY nach '{disp_target}' fehlgeschlagen: {copy_data}")

        out = {
            "status": "COPIED",
            "uids": uids,
            "source_folder": disp_source,
            "target_folder": disp_target,
            "affected_messages": previews,
        }
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print(f"✅ {len(uids)} E-Mail(s) erfolgreich von '{disp_source}' nach '{disp_target}' kopiert.")
        return 0
    finally:
        safe_logout(conn)


def cmd_trash(args: argparse.Namespace) -> int:
    """Soft-delete message(s) by moving them into the Trash / Papierkorb folder."""
    accounts = load_accounts()
    acc = resolve_account(accounts, args.account)
    uids = normalize_uids(args.uids)
    conn = connect_imap(acc)
    try:
        caps = get_server_capabilities(conn)
        folders = list_imap_folders(conn)
        raw_source, disp_source = resolve_folder_name(conn, args.folder, folders_cache=folders, must_exist=True)
        if args.trash_folder:
            raw_trash, disp_trash = resolve_folder_name(
                conn, args.trash_folder, folders_cache=folders, must_exist=True
            )
        else:
            raw_trash, disp_trash = detect_trash_folder(conn, acc)

        if raw_source == raw_trash:
            raise RuntimeError(
                f"Die E-Mail(s) befinden sich bereits im Papierkorb ('{disp_trash}'). "
                f"Ein erneutes Verschieben in den Papierkorb ist nicht nötig."
            )

        uv_ok, _uv_act = enforce_uidvalidity_guard(
            conn, raw_source, getattr(args, "expect_uidvalidity", None), json_mode=args.json
        )
        if not uv_ok:
            return 3

        previews = fetch_uid_previews(conn, raw_source, uids, caps=caps)
        details = (
            f"Soft-Delete: Verschiebe {len(uids)} E-Mail(s) aus '{disp_source}' "
            f"in den Papierkorb '{disp_trash}' (wiederherstellbar)"
        )

        if not enforce_write_safety_gate(
            acc,
            action_title="TRASH (Soft-Delete in Papierkorb)",
            action_details=details,
            previews=previews,
            dry_run=args.dry_run,
            assume_yes=args.yes,
            json_mode=args.json,
            interactive=getattr(args, "interactive", False),
            allow_bulk=getattr(args, "allow_bulk", False),
        ):
            return 0 if args.dry_run else 2

        res = execute_imap_move(conn, raw_source, raw_trash, uids, caps=caps)
        res["status"] = "TRASHED"
        res["affected_messages"] = previews
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(
                f"🗑️  {len(uids)} E-Mail(s) aus '{disp_source}' in den Papierkorb '{disp_trash}' "
                f"verschoben ({res['method']})."
            )
        return 0
    finally:
        safe_logout(conn)


def cmd_delete(args: argparse.Namespace) -> int:
    """
    Hard-delete message(s) via IMAP STORE +FLAGS (\\Deleted) + EXPUNGE.
    Requires explicit --hard flag in addition to the safety gate.
    """
    if not args.hard:
        raise RuntimeError(
            "SAFETY GATE: 'delete' führt eine permanente IMAP-Löschung (\\Deleted + EXPUNGE) durch! "
            "Nutze stattdessen 'trash' (Papierkorb) oder übergib explizit '--hard', wenn wirklich "
            "endgültig gelöscht werden soll."
        )

    accounts = load_accounts()
    acc = resolve_account(accounts, args.account)
    uids = normalize_uids(args.uids)
    conn = connect_imap(acc)
    try:
        caps = get_server_capabilities(conn)
        raw_source, disp_source = resolve_folder_name(conn, args.folder, must_exist=True)
        uv_ok, _uv_act = enforce_uidvalidity_guard(
            conn, raw_source, getattr(args, "expect_uidvalidity", None), json_mode=args.json
        )
        if not uv_ok:
            return 3
        previews = fetch_uid_previews(conn, raw_source, uids, caps=caps)
        expunge_proto = "RFC 4315 UID EXPUNGE" if "UIDPLUS" in caps else "RFC 3501 EXPUNGE"
        details = (
            f"⚠️  PERMANENTE LÖSCHUNG (Hard-Delete): Setze \\Deleted Flag und führe {expunge_proto} "
            f"für {len(uids)} E-Mail(s) in '{disp_source}' aus (NICHT WIEDERHERSTELLBAR)"
        )

        if not enforce_write_safety_gate(
            acc,
            action_title="DELETE (Permanente Hard-Delete Löschung)",
            action_details=details,
            previews=previews,
            dry_run=args.dry_run,
            assume_yes=args.yes,
            json_mode=args.json,
            interactive=getattr(args, "interactive", False),
            allow_bulk=getattr(args, "allow_bulk", False),
        ):
            return 0 if args.dry_run else 2

        typ, _ = conn.select(quote_folder(raw_source), readonly=False)
        if typ != "OK":
            raise RuntimeError(f"Ordner '{disp_source}' konnte nicht im Schreibmodus geöffnet werden.")

        uid_set = ",".join(uids)
        typ, store_data = conn.uid("STORE", uid_set, "+FLAGS.SILENT", "(\\Deleted)")
        if typ != "OK":
            raise RuntimeError(f"Konnte \\Deleted Flag nicht setzen: {store_data}")

        if "UIDPLUS" in caps:
            conn.uid("EXPUNGE", uid_set)
            method = "UID_EXPUNGE"
        else:
            conn.expunge()
            method = "EXPUNGE"

        out = {
            "status": "HARD_DELETED",
            "method": method,
            "uids": uids,
            "folder": disp_source,
            "affected_messages": previews,
        }
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print(f"✅ {len(uids)} E-Mail(s) in '{disp_source}' permanent gelöscht ({method}).")
        return 0
    finally:
        safe_logout(conn)


def cmd_flags(args: argparse.Namespace) -> int:
    """Inspect or modify standard IMAP FLAGS (RFC 3501) on one or more UIDs."""
    accounts = load_accounts()
    acc = resolve_account(accounts, args.account)
    uids = normalize_uids(args.uids)

    add_flags = normalize_flag_list(args.add_flags)
    remove_flags = normalize_flag_list(args.remove_flags)
    set_flags = normalize_flag_list(args.set_flags) if args.set_flags is not None else None

    if args.read:
        if "\\Seen" not in add_flags:
            add_flags.append("\\Seen")
    if args.unread:
        if "\\Seen" not in remove_flags:
            remove_flags.append("\\Seen")
    if args.star:
        if "\\Flagged" not in add_flags:
            add_flags.append("\\Flagged")
    if args.unstar:
        if "\\Flagged" not in remove_flags:
            remove_flags.append("\\Flagged")
    if args.answered:
        if "\\Answered" not in add_flags:
            add_flags.append("\\Answered")
    if args.unanswered:
        if "\\Answered" not in remove_flags:
            remove_flags.append("\\Answered")

    is_inspect_only = not add_flags and not remove_flags and set_flags is None

    conn = connect_imap(acc)
    try:
        caps = get_server_capabilities(conn)
        raw_folder, disp_folder = resolve_folder_name(conn, args.folder, must_exist=True)
        uv_ok, _uv_act = enforce_uidvalidity_guard(
            conn, raw_folder, getattr(args, "expect_uidvalidity", None), json_mode=args.json
        )
        if not uv_ok:
            return 3
        previews = fetch_uid_previews(conn, raw_folder, uids, caps=caps)

        if is_inspect_only:
            if args.json:
                print(json.dumps(previews, ensure_ascii=False, indent=2))
            else:
                print(f"=== IMAP FLAGS (Read-Only Inspektion) in [{acc['id']}]/{disp_folder} ===")
                for p in previews:
                    f_str = " ".join(p["flags"]) if p["flags"] else "(keine Flags)"
                    l_str = f" | LABELS: {', '.join(p['labels'])}" if p["labels"] else ""
                    print(f"- UID {p['uid']} | FLAGS: {f_str}{l_str} | Betreff: {p['subject']}")
            return 0

        ops_desc: list[str] = []
        if set_flags is not None:
            ops_desc.append(f"SET FLAGS = ({' '.join(set_flags)})")
        if add_flags:
            ops_desc.append(f"+FLAGS ({' '.join(add_flags)})")
        if remove_flags:
            ops_desc.append(f"-FLAGS ({' '.join(remove_flags)})")
        details = f"Ändere IMAP FLAGS in '{disp_folder}': {', '.join(ops_desc)}"

        if not enforce_write_safety_gate(
            acc,
            action_title="FLAGS (IMAP Status-Flags ändern)",
            action_details=details,
            previews=previews,
            dry_run=args.dry_run,
            assume_yes=args.yes,
            json_mode=args.json,
            interactive=getattr(args, "interactive", False),
            allow_bulk=getattr(args, "allow_bulk", False),
        ):
            return 0 if args.dry_run else 2

        typ, _ = conn.select(quote_folder(raw_folder), readonly=False)
        if typ != "OK":
            raise RuntimeError(f"Ordner '{disp_folder}' konnte nicht im Schreibmodus geöffnet werden.")

        uid_set = ",".join(uids)
        if set_flags is not None:
            flag_str = "(" + " ".join(set_flags) + ")"
            typ, data = conn.uid("STORE", uid_set, "FLAGS", flag_str)
            if typ != "OK":
                raise RuntimeError(f"IMAP STORE FLAGS fehlgeschlagen: {data}")
        if add_flags:
            flag_str = "(" + " ".join(add_flags) + ")"
            typ, data = conn.uid("STORE", uid_set, "+FLAGS", flag_str)
            if typ != "OK":
                raise RuntimeError(f"IMAP STORE +FLAGS fehlgeschlagen: {data}")
        if remove_flags:
            flag_str = "(" + " ".join(remove_flags) + ")"
            typ, data = conn.uid("STORE", uid_set, "-FLAGS", flag_str)
            if typ != "OK":
                raise RuntimeError(f"IMAP STORE -FLAGS fehlgeschlagen: {data}")

        updated = fetch_uid_previews(conn, raw_folder, uids, caps=caps)
        if args.json:
            print(
                json.dumps(
                    {
                        "status": "FLAGS_UPDATED",
                        "folder": disp_folder,
                        "operations": ops_desc,
                        "messages": updated,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"✅ IMAP FLAGS für {len(uids)} E-Mail(s) in '{disp_folder}' aktualisiert:")
            for u in updated:
                print(f"  • UID {u['uid']}: FLAGS = ({' '.join(u['flags'])}) | {u['subject']}")
        return 0
    finally:
        safe_logout(conn)


def cmd_labels(args: argparse.Namespace) -> int:
    """Inspect or modify Gmail X-GM-LABELS (or IMAP keyword flags as fallback) on UIDs."""
    accounts = load_accounts()
    acc = resolve_account(accounts, args.account)
    uids = normalize_uids(args.uids)

    add_labels = normalize_label_list(args.add)
    remove_labels = normalize_label_list(args.remove)
    set_labels = normalize_label_list(args.set) if args.set is not None else None
    is_inspect_only = not add_labels and not remove_labels and set_labels is None

    conn = connect_imap(acc)
    try:
        caps = get_server_capabilities(conn)
        has_gm_labels = "X-GM-EXT-1" in caps
        raw_folder, disp_folder = resolve_folder_name(conn, args.folder, must_exist=True)
        uv_ok, _uv_act = enforce_uidvalidity_guard(
            conn, raw_folder, getattr(args, "expect_uidvalidity", None), json_mode=args.json
        )
        if not uv_ok:
            return 3
        previews = fetch_uid_previews(conn, raw_folder, uids, caps=caps)

        if is_inspect_only:
            if args.json:
                print(json.dumps(previews, ensure_ascii=False, indent=2))
            else:
                proto = "X-GM-LABELS (Gmail Extension)" if has_gm_labels else "Standard IMAP Keywords (FLAGS)"
                print(f"=== LABELS ({proto}) in [{acc['id']}]/{disp_folder} ===")
                for p in previews:
                    l_str = ", ".join(p["labels"]) if p["labels"] else "(keine Labels)"
                    f_str = " ".join(p["flags"]) if p["flags"] else "(keine Flags)"
                    print(f"- UID {p['uid']} | LABELS: {l_str} | FLAGS: {f_str} | Betreff: {p['subject']}")
            return 0

        if not has_gm_labels and not args.use_keywords:
            raise RuntimeError(
                f"Der IMAP-Server für Konto [{acc['id']}] ({acc['host']}) unterstützt keine Gmail "
                f"X-GM-LABELS (Capability X-GM-EXT-1 fehlt). Nutze 'flags' für IMAP-Keywords, "
                f"'move' zum Umsortieren in Ordner oder übergib '--use-keywords'."
            )

        store_attr = "X-GM-LABELS" if has_gm_labels else "FLAGS"
        ops_desc: list[str] = []
        if set_labels is not None:
            ops_desc.append(f"SET {store_attr} = ({', '.join(set_labels)})")
        if add_labels:
            ops_desc.append(f"+{store_attr} ({', '.join(add_labels)})")
        if remove_labels:
            ops_desc.append(f"-{store_attr} ({', '.join(remove_labels)})")
        details = f"Ändere {store_attr} in '{disp_folder}': {', '.join(ops_desc)}"

        if not enforce_write_safety_gate(
            acc,
            action_title="LABELS (E-Mail-Labels / Tags verwalten)",
            action_details=details,
            previews=previews,
            dry_run=args.dry_run,
            assume_yes=args.yes,
            json_mode=args.json,
            interactive=getattr(args, "interactive", False),
            allow_bulk=getattr(args, "allow_bulk", False),
        ):
            return 0 if args.dry_run else 2

        typ, _ = conn.select(quote_folder(raw_folder), readonly=False)
        if typ != "OK":
            raise RuntimeError(f"Ordner '{disp_folder}' konnte nicht im Schreibmodus geöffnet werden.")

        uid_set = ",".join(uids)
        if set_labels is not None:
            typ, data = conn.uid("STORE", uid_set, store_attr, format_imap_label_list(set_labels))
            if typ != "OK":
                raise RuntimeError(f"IMAP STORE {store_attr} fehlgeschlagen: {data}")
        if add_labels:
            typ, data = conn.uid("STORE", uid_set, f"+{store_attr}", format_imap_label_list(add_labels))
            if typ != "OK":
                raise RuntimeError(f"IMAP STORE +{store_attr} fehlgeschlagen: {data}")
        if remove_labels:
            typ, data = conn.uid("STORE", uid_set, f"-{store_attr}", format_imap_label_list(remove_labels))
            if typ != "OK":
                raise RuntimeError(f"IMAP STORE -{store_attr} fehlgeschlagen: {data}")

        updated = fetch_uid_previews(conn, raw_folder, uids, caps=caps)
        if args.json:
            print(
                json.dumps(
                    {
                        "status": "LABELS_UPDATED",
                        "folder": disp_folder,
                        "operations": ops_desc,
                        "messages": updated,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"✅ LABELS für {len(uids)} E-Mail(s) in '{disp_folder}' aktualisiert:")
            for u in updated:
                print(
                    f"  • UID {u['uid']}: LABELS = [{', '.join(u['labels'])}] | "
                    f"FLAGS = ({' '.join(u['flags'])}) | {u['subject']}"
                )
        return 0
    finally:
        safe_logout(conn)


def cmd_mkdir(args: argparse.Namespace) -> int:
    """Create a new IMAP folder (target_folder)."""
    accounts = load_accounts()
    acc = resolve_account(accounts, args.account)
    conn = connect_imap(acc)
    try:
        folders = list_imap_folders(conn)
        raw_target, disp_target = resolve_folder_name(
            conn, args.target_folder, folders_cache=folders, must_exist=False
        )
        if any(f["raw"] == raw_target for f in folders):
            print(f"ℹ️  IMAP-Ordner '{disp_target}' (raw: {raw_target}) existiert bereits.")
            return 0

        details = f"Erstelle neuen IMAP-Ordner target_folder '{disp_target}' (raw UTF-7: {raw_target})"
        if not enforce_write_safety_gate(
            acc,
            action_title="MKDIR (Neuen IMAP-Ordner erstellen)",
            action_details=details,
            previews=[],
            dry_run=args.dry_run,
            assume_yes=args.yes,
            json_mode=args.json,
            interactive=getattr(args, "interactive", False),
            allow_bulk=getattr(args, "allow_bulk", False),
        ):
            return 0 if args.dry_run else 2

        typ, data = conn.create(quote_folder(raw_target))
        if typ != "OK":
            raise RuntimeError(f"IMAP CREATE für '{disp_target}' fehlgeschlagen: {data}")

        if args.json:
            print(
                json.dumps(
                    {"status": "FOLDER_CREATED", "target_folder": disp_target, "raw_folder": raw_target},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"✅ IMAP-Ordner '{disp_target}' (raw: {raw_target}) erfolgreich erstellt.")
        return 0
    finally:
        safe_logout(conn)


def _add_write_safety_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Nur Vorschau der betroffenen E-Mails anzeigen, ohne Änderungen am Postfach vorzunehmen",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Sicherheitsabfrage bestätigen (durch Agenten NUR nach expliziter Freigabe durch den Nutzer zu setzen!)",
    )
    parser.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help="Interaktive Bestätigungsabfrage im TTY aktivieren",
    )
    parser.add_argument(
        "--allow-bulk",
        "--force-bulk",
        dest="allow_bulk",
        action="store_true",
        help=f"Pflicht-Flag bei Bulk-Schreiboperationen mit mehr als {BULK_WRITE_THRESHOLD} E-Mails",
    )
    parser.add_argument(
        "--expect-uidvalidity",
        dest="expect_uidvalidity",
        help="Sicherheits-Guard: bricht mit Exit 3 ab, falls Server-UIDVALIDITY von diesem Wert abweicht",
    )
    parser.add_argument("--json", action="store_true", help="Ausgabe als JSON")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=(
            "Atlas Multi-Account IMAP Tool (Read-Only by default + Safety-Gated Write Operations: "
            "MOVE, COPY, TRASH, DELETE, FLAGS, LABELS, MKDIR)"
        )
    )
    p.add_argument("--root", help="Atlas ROOT folder (default: auto-detected from script path or $ATLAS_ROOT)")
    p.add_argument("--env", help="Explicit path to mail.env (default: <ROOT>/brain/_secrets/mail.env)")
    sub = p.add_subparsers(dest="cmd", required=True)

    # --- ONBOARDING / INIT ---
    p_init = sub.add_parser("init", help="Vorlage für brain/_secrets/mail.env (chmod 600) anlegen oder Konto ergänzen")
    p_init.add_argument("-a", "--account", default="MAIN", help="Account-ID (z. B. WORK, PERSONAL, GMAIL)")
    p_init.add_argument("--label", help="Anzeigename des Kontos")
    p_init.add_argument("--host", help="IMAP-Host (z. B. imap.gmail.com)")
    p_init.add_argument("--port", type=int, default=993, help="IMAP-Port (Default: 993)")
    p_init.add_argument("--user", help="E-Mail-Adresse / Login")
    p_init.add_argument("--password", help="App-Passwort / Passwort")
    p_init.add_argument("--force", action="store_true", help="Bestehenden Block überschreiben/ergänzen")
    p_init.set_defaults(func=cmd_init)

    # --- READ-ONLY COMMANDS ---
    p_acc = sub.add_parser("accounts", help="Alle konfigurierten E-Mail-Konten, IMAP-Capabilities & Status prüfen")
    p_acc.set_defaults(func=cmd_accounts)

    p_fld = sub.add_parser("folders", help="Alle IMAP-Ordner eines Kontos auflisten")
    p_fld.add_argument("-a", "--account", help="Account-ID oder E-Mail-Adresse")
    p_fld.add_argument("--json", action="store_true", help="Ausgabe als JSON")
    p_fld.set_defaults(func=cmd_folders)

    p_lst = sub.add_parser("list", help="Nachrichten in einem Ordner auflisten (Read-Only, fast HEADER.PEEK)")
    p_lst.add_argument("-a", "--account", help="Account-ID oder E-Mail-Adresse")
    p_lst.add_argument("-f", "--folder", default="INBOX", help="IMAP-Ordner (Default: INBOX)")
    p_lst.add_argument("-n", "--limit", type=int, default=50, help="Maximale Anzahl (Default: 50)")
    p_lst.add_argument("--since", help="Nur Nachrichten seit YYYY-MM-DD")
    p_lst.add_argument("--unread", action="store_true", help="Nur ungelesene Nachrichten (UNSEEN)")
    p_lst.add_argument("--flagged", action="store_true", help="Nur markierte Nachrichten (\\Flagged)")
    p_lst.add_argument("--with-body", action="store_true", help="Volltext-Snippets laden statt schnellem HEADER.PEEK")
    p_lst.add_argument("--body-chars", type=int, help="Snippet-Länge in Zeichen (impliziert --with-body; Default: 500)")
    p_lst.add_argument("--json", action="store_true", help="Ausgabe als JSON")
    p_lst.set_defaults(func=cmd_list)

    p_rd = sub.add_parser("read", help="Eine oder mehrere E-Mails inkl. Volltext, FLAGS, LABELS & Anhängen in einer IMAP-Session lesen (Read-Only)")
    p_rd.add_argument("uid", nargs="+", help="Eine oder mehrere Nachrichten-UIDs (z. B. `read 285 284 283`)")
    p_rd.add_argument("-a", "--account", help="Account-ID oder E-Mail-Adresse")
    p_rd.add_argument("-f", "--folder", default="INBOX", help="IMAP-Ordner (Default: INBOX)")
    p_rd.add_argument("--save-attachments", help="Zielordner zum Speichern von Anhängen")
    p_rd.add_argument("--json", action="store_true", help="Ausgabe als JSON")
    p_rd.set_defaults(func=cmd_read)

    p_srch = sub.add_parser("search", help="Volltext-, Header-, Anhang- & Label-Suche via UID SEARCH + Fallback (Read-Only)")
    p_srch.add_argument("query", help="Suchbegriff (Betreff, Absender, Empfänger, Text, Anhang, Label)")
    p_srch.add_argument("-a", "--account", help="Account-ID oder E-Mail-Adresse")
    p_srch.add_argument("-f", "--folder", default="INBOX", help="IMAP-Ordner (Default: INBOX)")
    p_srch.add_argument("-n", "--limit", type=int, default=50, help="Max. Treffer")
    p_srch.add_argument("--scan-limit", type=int, default=300, help="Max. zu durchsuchende Mails")
    p_srch.add_argument("--since", help="Optional: nur Nachrichten seit YYYY-MM-DD")
    p_srch.add_argument("--json", action="store_true", help="Ausgabe als JSON")
    p_srch.set_defaults(func=cmd_search)

    p_ing = sub.add_parser(
        "ingest",
        help="Read-Only 0-Token Bridge: speichert .ics/.pdf Anhänge + Provenance-Stubs in brain/inbox/ mit UIDVALIDITY-Cursor",
    )
    p_ing.add_argument("-a", "--account", help="Account-ID oder E-Mail-Adresse (Default: aktives Hauptkonto)")
    p_ing.add_argument("--all-accounts", action="store_true", help="Alle konfigurierten Konten scannen")
    p_ing.add_argument("-f", "--folder", default="INBOX", help="IMAP-Ordner (Default: INBOX)")
    p_ing.add_argument("-n", "--limit", type=int, default=50, help="Max. neue UIDs pro Lauf (Default: 50)")
    p_ing.add_argument("--since", help="Optional: nur Nachrichten seit YYYY-MM-DD")
    p_ing.add_argument("--include-all", action="store_true", help="Auch reine Text-Mails ohne .ics/.pdf als Stub ablegen")
    p_ing.add_argument("--reset-cursor", action="store_true", help="Gespeicherten UID-Cursor für diesen Ordner zurücksetzen")
    p_ing.add_argument("--backfill", action="store_true", help="Auch bereits hinter dem Cursor liegende UIDs idempotent nachladen")
    p_ing.add_argument("--execute", action="store_true", help="Dateien in brain/inbox/ & Cursor in state.json schreiben")
    p_ing.add_argument("--json", action="store_true", help="Ausgabe als JSON")
    p_ing.set_defaults(func=cmd_ingest)

    p_aud = sub.add_parser("audit", help="Komplett-Scan über Posteingang & Gesendet / Alle Nachrichten (Read-Only)")
    p_aud.add_argument("-a", "--account", help="Account-ID oder E-Mail-Adresse")
    p_aud.add_argument("-n", "--limit", type=int, default=200, help="Max. Mails pro Ordner (0 = alle)")
    p_aud.add_argument("--since", help="Optional: nur seit YYYY-MM-DD")
    p_aud.add_argument("--out", help="Optional: Pfad für vollständigen JSON-Export")
    p_aud.add_argument("--json", action="store_true", help="Ausgabe als JSON")
    p_aud.set_defaults(func=cmd_audit)

    p_dig = sub.add_parser(
        "digest",
        help="Kompakter Thread-Digest (gruppiert per Message-ID/In-Reply-To/References + Subject, 60-80%% weniger Tokens)",
    )
    p_dig.add_argument("-a", "--account", help="Account-ID oder E-Mail-Adresse")
    p_dig.add_argument("--all-accounts", action="store_true", help="Alle konfigurierten Konten zusammenfassen")
    p_dig.add_argument("-f", "--folder", default="INBOX", help="IMAP-Ordner (Default: INBOX)")
    p_dig.add_argument("-n", "--limit", type=int, default=100, help="Max. Mails pro Konto (Default: 100)")
    p_dig.add_argument("--since", help="Nur Nachrichten seit YYYY-MM-DD oder relativ (z. B. -2d, -1w)")
    p_dig.add_argument("--unread", action="store_true", help="Nur ungelesene Nachrichten (UNSEEN)")
    p_dig.add_argument("--flagged", action="store_true", help="Nur markierte Nachrichten (\\Flagged)")
    p_dig.add_argument("--json", action="store_true", help="Ausgabe als JSON")
    p_dig.set_defaults(func=cmd_digest)

    p_tri = sub.add_parser(
        "triage",
        help="0-Token Mail->Calendar Triage: prüft .ics-Einladungen in brain/inbox/ deterministisch gegen FreeBusy",
    )
    p_tri.add_argument("--days", type=int, default=14, help="Vorausschau in Tagen (Default: 14)")
    p_tri.add_argument("--remote", action="store_true", help="Zusätzlich Remote-FreeBusy abfragen (Standard: lokal)")
    p_tri.add_argument("--json", action="store_true", help="Ausgabe als JSON")
    p_tri.set_defaults(func=cmd_triage)

    # --- SAFETY-GATED WRITE COMMANDS ---
    p_mv = sub.add_parser(
        "move",
        help="E-Mail(s) per RFC 6851 MOVE (oder Fallback) in einen target_folder verschieben (Safety-Gated)",
    )
    p_mv.add_argument("uids", nargs="+", help="Eine oder mehrere Nachrichten-UIDs (z. B. 101 102)")
    p_mv.add_argument("-t", "--target-folder", required=True, dest="target_folder", help="Zielordner (target_folder)")
    p_mv.add_argument("-a", "--account", help="Account-ID oder E-Mail-Adresse")
    p_mv.add_argument("-f", "--folder", default="INBOX", help="Quellordner (Default: INBOX)")
    p_mv.add_argument(
        "--create-folder",
        action="store_true",
        help="target_folder automatisch anlegen, falls er noch nicht existiert",
    )
    _add_write_safety_args(p_mv)
    p_mv.set_defaults(func=cmd_move)

    p_cp = sub.add_parser("copy", help="E-Mail(s) per RFC 3501 COPY in einen target_folder kopieren (Safety-Gated)")
    p_cp.add_argument("uids", nargs="+", help="Eine oder mehrere Nachrichten-UIDs")
    p_cp.add_argument("-t", "--target-folder", required=True, dest="target_folder", help="Zielordner (target_folder)")
    p_cp.add_argument("-a", "--account", help="Account-ID oder E-Mail-Adresse")
    p_cp.add_argument("-f", "--folder", default="INBOX", help="Quellordner (Default: INBOX)")
    _add_write_safety_args(p_cp)
    p_cp.set_defaults(func=cmd_copy)

    p_tr = sub.add_parser(
        "trash",
        help="Soft-Delete: E-Mail(s) sicher in den Papierkorb (\\Trash) verschieben (Safety-Gated)",
    )
    p_tr.add_argument("uids", nargs="+", help="Eine oder mehrere Nachrichten-UIDs")
    p_tr.add_argument("-a", "--account", help="Account-ID oder E-Mail-Adresse")
    p_tr.add_argument("-f", "--folder", default="INBOX", help="Quellordner (Default: INBOX)")
    p_tr.add_argument("--trash-folder", help="Optional: Expliziter Name des Papierkorb-Ordners")
    _add_write_safety_args(p_tr)
    p_tr.set_defaults(func=cmd_trash)

    p_del = sub.add_parser(
        "delete",
        help="Hard-Delete: E-Mail(s) per \\Deleted + EXPUNGE permanent löschen (Erfordert --hard & Safety-Gate)",
    )
    p_del.add_argument("uids", nargs="+", help="Eine oder mehrere Nachrichten-UIDs")
    p_del.add_argument("-a", "--account", help="Account-ID oder E-Mail-Adresse")
    p_del.add_argument("-f", "--folder", default="INBOX", help="Quellordner (Default: INBOX)")
    p_del.add_argument(
        "--hard",
        action="store_true",
        help="Pflicht-Flag zur Bestätigung einer unwiderruflichen Löschung (statt 'trash')",
    )
    _add_write_safety_args(p_del)
    p_del.set_defaults(func=cmd_delete)

    p_flg = sub.add_parser(
        "flags",
        help="IMAP FLAGS (\\Seen, \\Flagged, \\Answered etc.) inspizieren oder ändern (Safety-Gated)",
    )
    p_flg.add_argument("uids", nargs="+", help="Eine oder mehrere Nachrichten-UIDs")
    p_flg.add_argument("-a", "--account", help="Account-ID oder E-Mail-Adresse")
    p_flg.add_argument("-f", "--folder", default="INBOX", help="IMAP-Ordner (Default: INBOX)")
    p_flg.add_argument("--read", action="store_true", help="Als gelesen markieren (+FLAGS \\Seen)")
    p_flg.add_argument("--unread", action="store_true", help="Als ungelesen markieren (-FLAGS \\Seen)")
    p_flg.add_argument("--star", "--flag", dest="star", action="store_true", help="Markieren / Stern setzen (+FLAGS \\Flagged)")
    p_flg.add_argument("--unstar", "--unflag", dest="unstar", action="store_true", help="Markierung entfernen (-FLAGS \\Flagged)")
    p_flg.add_argument("--answered", action="store_true", help="Als beantwortet markieren (+FLAGS \\Answered)")
    p_flg.add_argument("--unanswered", action="store_true", help="Beantwortet-Flag entfernen (-FLAGS \\Answered)")
    p_flg.add_argument("--add-flags", nargs="+", help="Beliebige IMAP FLAGS hinzufügen (z. B. '\\Seen,\\Flagged')")
    p_flg.add_argument("--remove-flags", nargs="+", help="Beliebige IMAP FLAGS entfernen")
    p_flg.add_argument("--set-flags", nargs="*", help="IMAP FLAGS komplett überschreiben")
    _add_write_safety_args(p_flg)
    p_flg.set_defaults(func=cmd_flags)

    p_lbl = sub.add_parser(
        "labels",
        help="Gmail X-GM-LABELS (oder IMAP Keyword-Labels) inspizieren oder ändern (Safety-Gated)",
    )
    p_lbl.add_argument("uids", nargs="+", help="Eine oder mehrere Nachrichten-UIDs")
    p_lbl.add_argument("-a", "--account", help="Account-ID oder E-Mail-Adresse")
    p_lbl.add_argument("-f", "--folder", default="INBOX", help="IMAP-Ordner (Default: INBOX)")
    p_lbl.add_argument("--add", nargs="+", help="Labels hinzufügen (z. B. --add 'Steuern' 'Wichtig')")
    p_lbl.add_argument("--remove", nargs="+", help="Labels entfernen")
    p_lbl.add_argument("--set", nargs="*", help="Labels komplett ersetzen")
    p_lbl.add_argument(
        "--use-keywords",
        action="store_true",
        help="Auf Nicht-Gmail-Servern Standard-IMAP-FLAGS als Keyword-Fallback verwenden",
    )
    _add_write_safety_args(p_lbl)
    p_lbl.set_defaults(func=cmd_labels)

    p_mk = sub.add_parser(
        "mkdir",
        aliases=["create-folder"],
        help="Neuen IMAP-Ordner (target_folder) anlegen (Safety-Gated)",
    )
    p_mk.add_argument("target_folder", help="Name des anzulegenden IMAP-Ordners (target_folder)")
    p_mk.add_argument("-a", "--account", help="Account-ID oder E-Mail-Adresse")
    _add_write_safety_args(p_mk)
    p_mk.set_defaults(func=cmd_mkdir)

    return p


def main(argv: list[str] | None = None) -> int:
    global SECRETS_PATH
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "root", None) or getattr(args, "env", None):
        SECRETS_PATH = resolve_default_secrets_path(explicit_root=args.root, explicit_env=args.env)
    try:
        return args.func(args)
    except Exception as exc:
        print(f"Fehler: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
