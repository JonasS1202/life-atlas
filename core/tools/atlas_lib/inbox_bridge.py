"""Mobile Zero-Friction Voice & Photo Capture Bridge (`brain/inbox/`).

Pure Python 3 standard library only (`urllib.request`, `xml.etree.ElementTree`, `hashlib`,
`base64`, `json`, `os`, `pathlib`, `re`). Supports two opt-in transport modes:
  1. WebDAV (`PROPFIND Depth: 1` + `GET`) for iCloud/Nextcloud/ownCloud folders
  2. Stateless HTTP Relay (`GET <url>/api/inbox/pull` with `Authorization: Bearer <token>`)

Security & Hygiene Guarantees:
  - Credentials loaded ONLY from `brain/_secrets/inbox.env` (`chmod 600`) or `ATLAS_INBOX_*` env vars.
  - Strict `<!DOCTYPE` / `<!ENTITY` XXE guard before XML parsing.
  - `Path(name).name` + filename sanitization + `resolve().parent` path-confinement guard.
  - SHA-256 content deduplication persisted atomically in `brain/_atlas/cache/inbox_bridge.json`.
  - Atomic writes (`tmp` + `os.replace`) into `brain/inbox/`, collision suffix `_2`/`_3` (never overwrites).
  - Automatic Markdown metadata stubs for audio/image/PDF captures (`.m4a/.mp3/.wav/.ogg/.jpg/.png/.pdf`).
  - Remote files are NEVER deleted/acknowledged unless BOTH `execute=True` AND `ack=True`.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

MEDIA_EXTS: frozenset[str] = frozenset({
    ".m4a", ".mp3", ".wav", ".ogg", ".opus", ".aac", ".flac",
    ".jpg", ".jpeg", ".png", ".webp", ".heic", ".gif", ".pdf",
})
AUDIO_EXTS: frozenset[str] = frozenset({".m4a", ".mp3", ".wav", ".ogg", ".opus", ".aac", ".flac"})
IMAGE_EXTS: frozenset[str] = frozenset({".jpg", ".jpeg", ".png", ".webp", ".heic", ".gif"})
MAX_CAPTURE_BYTES = 25 * 1024 * 1024  # 25 MB safety cap per capture

_XML_DTD_RX = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.I)


def _secrets_env_path(brain: str) -> str:
    return os.path.join(brain, "_secrets", "inbox.env")


def _cache_state_path(brain: str) -> str:
    return os.path.join(brain, "_atlas", "cache", "inbox_bridge.json")


def load_inbox_config(brain: str) -> dict[str, str]:
    """Load inbox bridge config from `brain/_secrets/inbox.env` merged with `ATLAS_INBOX_*` env vars."""
    cfg: dict[str, str] = {}
    env_p = _secrets_env_path(brain)
    if os.path.isfile(env_p):
        try:
            with open(env_p, encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    ln = raw.strip()
                    if not ln or ln.startswith("#") or "=" not in ln:
                        continue
                    k, v = ln.split("=", 1)
                    k = k.strip()
                    v = v.strip()
                    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                        v = v[1:-1]
                    if k:
                        cfg[k] = v
        except OSError:
            pass
    for key in (
        "ATLAS_INBOX_SOURCE",
        "ATLAS_INBOX_WEBDAV_URL",
        "ATLAS_INBOX_WEBDAV_USER",
        "ATLAS_INBOX_WEBDAV_PASSWORD",
        "ATLAS_INBOX_RELAY_URL",
        "ATLAS_INBOX_TOKEN",
    ):
        val = os.environ.get(key)
        if val is not None and val.strip():
            cfg[key] = val.strip()
    return cfg


def save_inbox_config(brain: str, entries: dict[str, str]) -> str:
    """Persist inbox bridge config atomically to `brain/_secrets/inbox.env` with `0o600` permissions."""
    env_p = _secrets_env_path(brain)
    os.makedirs(os.path.dirname(env_p), exist_ok=True)
    tmp_p = f"{env_p}.{os.getpid()}.tmp"
    lines = ["# Atlas Mobile Inbox Bridge Configuration (chmod 600)"]
    for k in sorted(entries.keys()):
        v = str(entries[k]).replace("\r", "").replace("\n", "")
        escaped = v.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'{k}="{escaped}"')
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    fd = os.open(tmp_p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(payload)
    try:
        os.chmod(tmp_p, 0o600)
    except OSError:
        pass
    os.replace(tmp_p, env_p)
    return env_p


def sanitize_capture_filename(name: str, default_ext: str = ".md") -> str:
    """Sanitize a remote capture filename against path traversal, dotfiles, and unsafe characters."""
    raw = urllib.parse.unquote(str(name or "")).replace("\\", "/")
    base = Path(raw).name
    # Strip leading dots (no dotfiles / hidden files) and control chars
    base = re.sub(r"[\x00-\x1f\x7f<>:\"|?*]", "", base).lstrip(". ").strip()
    if not base or base in (".", ".."):
        return f"capture{default_ext}"
    stem = Path(base).stem.lstrip(". ").strip()
    ext = Path(base).suffix.lower()
    stem = re.sub(r"\s+", "-", stem)
    stem = re.sub(r"[^A-Za-z0-9ÄÖÜäöüß._\-]", "_", stem).strip("._-")
    if not stem:
        stem = "capture"
    if not ext or not re.match(r"^\.[a-z0-9]{1,8}$", ext):
        ext = default_ext
    return f"{stem[:80]}{ext}"


def _unique_inbox_path(inbox_dir: str, filename: str) -> Path:
    inbox_real = Path(inbox_dir).resolve()
    clean = sanitize_capture_filename(filename)
    cand = (inbox_real / clean).resolve()
    if cand.parent != inbox_real:
        raise ValueError(f"Path traversal blocked for filename: {filename}")
    if not cand.exists():
        return cand
    stem = cand.stem
    ext = cand.suffix
    for idx in range(2, 1000):
        nxt = (inbox_real / f"{stem}_{idx}{ext}").resolve()
        if nxt.parent != inbox_real:
            raise ValueError(f"Path traversal blocked for filename: {filename}")
        if not nxt.exists():
            return nxt
    raise OSError(f"Too many filename collisions for {clean}")


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, target)


def _load_bridge_state(brain: str) -> dict[str, Any]:
    p = _cache_state_path(brain)
    if os.path.isfile(p):
        try:
            with open(p, encoding="utf-8", errors="replace") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and isinstance(data.get("seen_sha256"), dict):
                return data
        except (OSError, ValueError):
            pass
    return {"version": 1, "seen_sha256": {}}


def _save_bridge_state(brain: str, state: dict[str, Any]) -> None:
    p = Path(_cache_state_path(brain))
    state["updated"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _atomic_write_bytes(p, (json.dumps(state, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def _http_request(
    url: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: float = 15.0,
    opener: Any = None,
) -> tuple[int, bytes, dict[str, str]]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    fn = opener if opener is not None else urllib.request.urlopen
    with fn(req, timeout=timeout) as resp:
        status = int(getattr(resp, "status", 200))
        body = resp.read(MAX_CAPTURE_BYTES + 1)
        if len(body) > MAX_CAPTURE_BYTES:
            raise ValueError(f"Capture exceeds {MAX_CAPTURE_BYTES // (1024 * 1024)} MB safety cap")
        hdrs = {k.lower(): v for k, v in dict(getattr(resp, "headers", {}) or {}).items()}
        return status, body, hdrs


def _auth_headers(token: str = "", user: str = "", password: str = "") -> dict[str, str]:
    hdrs: dict[str, str] = {"User-Agent": "Atlas-InboxBridge/2.0"}
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    elif user:
        raw = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        hdrs["Authorization"] = f"Basic {raw}"
    return hdrs


def _parse_webdav_propfind(xml_bytes: bytes, base_url: str) -> list[dict[str, str]]:
    """Parse WebDAV `PROPFIND` XML safely (blocking `<!DOCTYPE`/`<!ENTITY`) into downloadable file entries."""
    if _XML_DTD_RX.search(xml_bytes):
        raise ValueError("Blocked unsafe XML DTD/ENTITY declaration in WebDAV response")
    root = ET.fromstring(xml_bytes)
    base_parsed = urllib.parse.urlparse(base_url)
    base_path = base_parsed.path.rstrip("/")
    items: list[dict[str, str]] = []

    def _local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()

    for elem in root.iter():
        if _local(elem.tag) != "response":
            continue
        href = ""
        is_collection = False
        for child in elem.iter():
            ltag = _local(child.tag)
            if ltag == "href" and child.text and not href:
                href = child.text.strip()
            elif ltag == "collection":
                is_collection = True
        if not href or is_collection:
            continue
        full_url = urllib.parse.urljoin(base_url.rstrip("/") + "/", href)
        cand_path = urllib.parse.urlparse(full_url).path.rstrip("/")
        if cand_path == base_path or not cand_path:
            continue
        fname = Path(urllib.parse.unquote(cand_path)).name
        if not fname:
            continue
        items.append({"id": full_url, "filename": fname, "download_url": full_url})
    return items


def _build_media_stub_markdown(
    media_filename: str,
    source: str,
    sha256: str,
    size_bytes: int,
    today_iso: str,
    note: str = "",
) -> str:
    ext = Path(media_filename).suffix.lower()
    if ext in AUDIO_EXTS:
        kind = "Voice capture"
        tag_extra = "audio"
    elif ext in IMAGE_EXTS:
        kind = "Photo capture"
        tag_extra = "photo"
    else:
        kind = "Document capture"
        tag_extra = "document"
    encoded_name = urllib.parse.quote(media_filename)
    lines = [
        "---",
        f"summary: {kind} imported via {source} ({media_filename})",
        f"tags: [inbox, capture, {tag_extra}]",
        f"verified: {today_iso}",
        f"source: inbox_bridge:{source}",
        f"sha256: {sha256[:16]}",
        "---",
        f"# {kind}: {media_filename}",
        "",
        f"- **Captured:** {today_iso} (`{source}`)",
        f"- **Attachment:** [{media_filename}]({encoded_name}) (`{size_bytes:,}` bytes, `sha256:{sha256[:12]}`)",
    ]
    if note:
        lines.append(f"- **Note:** {note}")
    if ext in AUDIO_EXTS:
        lines.extend(["", "## Transcript / Notes", "", "<!-- Pending transcription or filing via /atlas-sort -->"])
    else:
        lines.extend(["", "## Context", "", "<!-- Pending review and filing via /atlas-sort -->"])
    return "\n".join(lines) + "\n"


def pull_inbox_captures(
    brain: str,
    source: str = "auto",
    url: str = "",
    token: str = "",
    user: str = "",
    password: str = "",
    execute: bool = False,
    limit: int = 25,
    ack: bool = False,
    opener: Any = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """Pull voice notes, photos, and text captures from WebDAV or HTTP Relay into `brain/inbox/`.

    Dry-run by default (`execute=False`): inspects remote items and checks SHA-256 duplicates without
    writing to disk or acknowledging remote items. Remote deletion/ACK occurs ONLY when `execute=True`
    AND `ack=True`.
    """
    cfg = load_inbox_config(brain)
    ref_today = (today or dt.date.today()).isoformat()
    eff_limit = max(1, min(100, int(limit or 25)))

    src = str(source or cfg.get("ATLAS_INBOX_SOURCE") or "auto").strip().lower()
    if url and src == "auto":
        # Explicit --url always overrides saved config URLs; infer relay only if URL already points to /api/inbox, else webdav
        if "/api/inbox" in url.lower():
            src = "relay"
            relay_url = url
            webdav_url = cfg.get("ATLAS_INBOX_WEBDAV_URL", "")
        else:
            src = "webdav"
            webdav_url = url
            relay_url = cfg.get("ATLAS_INBOX_RELAY_URL", "")
    else:
        webdav_url = url if (url and src == "webdav") else cfg.get("ATLAS_INBOX_WEBDAV_URL", "")
        relay_url = url if (url and src == "relay") else cfg.get("ATLAS_INBOX_RELAY_URL", "")
    eff_token = token or cfg.get("ATLAS_INBOX_TOKEN", "")
    eff_user = user or cfg.get("ATLAS_INBOX_WEBDAV_USER", "")
    eff_pass = password or cfg.get("ATLAS_INBOX_WEBDAV_PASSWORD", "")

    if src == "auto":
        if relay_url:
            src = "relay"
        elif webdav_url:
            src = "webdav"
        else:
            return {
                "ok": False,
                "source": "unconfigured",
                "pulled": 0,
                "skipped_dup": 0,
                "acked": 0,
                "errors": [
                    "Inbox bridge not configured. Set `ATLAS_INBOX_WEBDAV_URL` or `ATLAS_INBOX_RELAY_URL` in `brain/_secrets/inbox.env` (chmod 600) or pass `--url`."
                ],
                "files": [],
                "dry_run": not execute,
            }

    target_url = relay_url if src == "relay" else webdav_url
    if not target_url:
        return {
            "ok": False,
            "source": src,
            "pulled": 0,
            "skipped_dup": 0,
            "acked": 0,
            "errors": [f"Missing URL for inbox bridge source `{src}`."],
            "files": [],
            "dry_run": not execute,
        }

    headers = _auth_headers(token=eff_token, user=eff_user, password=eff_pass)
    errors: list[str] = []
    remote_items: list[dict[str, Any]] = []

    try:
        if src == "webdav":
            prop_hdrs = dict(headers)
            prop_hdrs["Depth"] = "1"
            prop_hdrs["Content-Type"] = "application/xml; charset=utf-8"
            prop_body = b'<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/></d:prop></d:propfind>'
            st, xml_data, _ = _http_request(target_url, method="PROPFIND", headers=prop_hdrs, data=prop_body, opener=opener)
            if st not in (200, 207):
                raise RuntimeError(f"WebDAV PROPFIND failed with HTTP {st}")
            remote_items = _parse_webdav_propfind(xml_data, target_url)[:eff_limit]
        elif src == "relay":
            pull_url = target_url.rstrip("/") + f"/api/inbox/pull?limit={eff_limit}"
            st, raw_json, _ = _http_request(pull_url, method="GET", headers=headers, opener=opener)
            if st != 200:
                raise RuntimeError(f"HTTP Relay pull failed with HTTP {st}")
            parsed = json.loads(raw_json.decode("utf-8", errors="replace"))
            if isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
                remote_items = parsed["items"][:eff_limit]
            elif isinstance(parsed, list):
                remote_items = parsed[:eff_limit]
            else:
                raise ValueError("Relay response must be a JSON list or {'items': [...]}")
        else:
            raise ValueError(f"Unsupported inbox bridge source: {src}")
    except Exception as exc:
        return {
            "ok": False,
            "source": src,
            "pulled": 0,
            "skipped_dup": 0,
            "acked": 0,
            "errors": [str(exc)],
            "files": [],
            "dry_run": not execute,
        }

    inbox_dir = os.path.join(brain, "inbox")
    state = _load_bridge_state(brain)
    seen = state.setdefault("seen_sha256", {})

    pulled = 0
    skipped_dup = 0
    acked = 0
    files_out: list[dict[str, Any]] = []
    relay_ack_ids: list[str] = []

    for item in remote_items:
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("filename") or item.get("name") or f"capture-{item.get('id') or pulled}.md")
        try:
            if item.get("content_b64") is not None:
                raw_bytes = base64.b64decode(str(item["content_b64"]))
            elif item.get("content") is not None:
                raw_bytes = str(item["content"]).encode("utf-8")
            elif item.get("download_url"):
                st_f, raw_bytes, _ = _http_request(str(item["download_url"]), method="GET", headers=headers, opener=opener)
                if st_f != 200:
                    raise RuntimeError(f"GET {raw_name} returned HTTP {st_f}")
            else:
                raise ValueError(f"Item `{raw_name}` missing content/content_b64/download_url")

            if len(raw_bytes) > MAX_CAPTURE_BYTES:
                raise ValueError(f"Item `{raw_name}` exceeds size cap")
            sha = hashlib.sha256(raw_bytes).hexdigest()
            if sha in seen:
                skipped_dup += 1
                continue

            clean_name = sanitize_capture_filename(raw_name)
            dest_path = _unique_inbox_path(inbox_dir, clean_name) if execute else (Path(inbox_dir) / clean_name)
            stub_path: Path | None = None
            ext = dest_path.suffix.lower()

            if execute:
                _atomic_write_bytes(dest_path, raw_bytes)
                if ext in MEDIA_EXTS:
                    stub_name = f"{dest_path.stem}.md"
                    stub_path = _unique_inbox_path(inbox_dir, stub_name)
                    stub_md = _build_media_stub_markdown(
                        media_filename=dest_path.name,
                        source=src,
                        sha256=sha,
                        size_bytes=len(raw_bytes),
                        today_iso=ref_today,
                        note=str(item.get("note") or ""),
                    )
                    _atomic_write_bytes(stub_path, stub_md.encode("utf-8"))
                seen[sha] = {
                    "filename": dest_path.name,
                    "stub": stub_path.name if stub_path else None,
                    "source": src,
                    "pulled_at": ref_today,
                }
                if ack:
                    if src == "webdav" and item.get("download_url"):
                        try:
                            _http_request(str(item["download_url"]), method="DELETE", headers=headers, opener=opener)
                            acked += 1
                        except Exception as exc_del:
                            errors.append(f"WebDAV DELETE failed for {dest_path.name}: {exc_del}")
                    elif src == "relay" and item.get("id"):
                        relay_ack_ids.append(str(item["id"]))

            files_out.append({
                "filename": dest_path.name,
                "stub": (stub_path.name if stub_path else (f"{dest_path.stem}.md" if ext in MEDIA_EXTS else None)),
                "sha256": sha[:16],
                "bytes": len(raw_bytes),
                "written": bool(execute),
            })
            pulled += 1
        except Exception as exc:
            errors.append(f"{raw_name}: {exc}")

    if execute:
        if relay_ack_ids and ack and src == "relay":
            try:
                ack_url = target_url.rstrip("/") + "/api/inbox/ack"
                ack_hdrs = dict(headers)
                ack_hdrs["Content-Type"] = "application/json"
                _http_request(ack_url, method="POST", headers=ack_hdrs, data=json.dumps({"ids": relay_ack_ids}).encode("utf-8"), opener=opener)
                acked += len(relay_ack_ids)
            except Exception as exc_ack:
                errors.append(f"Relay ACK failed: {exc_ack}")
        if pulled > 0:
            _save_bridge_state(brain, state)

    return {
        "ok": len(errors) == 0,
        "source": src,
        "pulled": pulled,
        "skipped_dup": skipped_dup,
        "acked": acked,
        "errors": errors,
        "files": files_out,
        "dry_run": not execute,
    }
