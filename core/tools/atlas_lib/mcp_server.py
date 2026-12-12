"""Minimal Pure-Stdlib MCP (Model Context Protocol) Server over stdio for Atlas.

Strictly opt-in (`atlas.py mcp-serve`) for MCP clients without a native hook system
(e.g., Claude Desktop, Cursor, Codex). Zero external dependencies, zero always-on token cost
for standard CLI/hook users, and strict security confinement (never exposes `brain/_atlas/`
or `brain/_secrets/`).

Implements JSON-RPC 2.0 newline-delimited framing (standard MCP stdio):
  - `initialize` (`protocolVersion: "2024-11-05"`)
  - `notifications/initialized`
  - `ping`
  - `tools/list`
  - `tools/call` (5 encapsulated tools: `atlas_find`, `atlas_context`, `atlas_where`,
    `atlas_calendar`, `atlas_todo`)
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
from typing import Any

from . import cal_engine
from . import graph_engine

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "atlas-mcp", "version": "2.0.0"}

# JSON-RPC 2.0 Standard Error Codes
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603

_FORBIDDEN_PATH_RX = re.compile(r"(?i)(?:^|[/\\])(?:_atlas|_secrets)(?:[/\\]|$)|\.\.")

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "atlas_find",
        "description": "Search Atlas knowledge pages using FTS5 + graph ranking (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query keywords."},
                "limit": {"type": "integer", "default": 8, "minimum": 1, "maximum": 30},
            },
            "required": ["query"],
        },
    },
    {
        "name": "atlas_context",
        "description": "Build a token-budgeted 1-hop context dossier around a knowledge page (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "page": {"type": "string", "description": "Page path, title, or alias."},
                "hops": {"type": "integer", "default": 1, "minimum": 0, "maximum": 2},
                "budget": {"type": "integer", "default": 16000, "minimum": 1000, "maximum": 48000},
            },
            "required": ["page"],
        },
    },
    {
        "name": "atlas_where",
        "description": "Suggest the canonical Atlas page to extend or target folder for a new topic (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "Topic, entity, or fact category to file."},
            },
            "required": ["topic"],
        },
    },
    {
        "name": "atlas_calendar",
        "description": "List upcoming Atlas calendar timeline items, deadlines, and open to-dos (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "default": 14, "minimum": 1, "maximum": 90},
                "include_done": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "atlas_todo",
        "description": (
            "List or safely triage Atlas to-dos (`list`, `add`, `done`, `move`, `unschedule`, `skip`). "
            "Write actions require explicit `execute=true`; otherwise returns a dry-run preview."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "add", "done", "move", "unschedule", "skip"],
                    "default": "list",
                },
                "target": {"type": "string", "default": "", "description": "1-based task number or title substring."},
                "to": {"type": "string", "default": "", "description": "Target date spec (`YYYY-MM-DD`, `today`, `tomorrow`, `+3d`, weekday)."},
                "title": {"type": "string", "default": "", "description": "Task title (for `add`)."},
                "execute": {"type": "boolean", "default": False, "description": "Must be true to perform mutations."},
            },
        },
    },
]


def _is_forbidden_ref(ref: str) -> bool:
    return bool(_FORBIDDEN_PATH_RX.search(str(ref or "").replace("\\", "/")))


def _jsonrpc_ok(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_err(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": int(code), "message": str(message)}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _tool_result_text(text: str, is_error: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"content": [{"type": "text", "text": str(text)}]}
    if is_error:
        out["isError"] = True
    return out


def _unpack_search_hits(res: Any, idx: dict[str, Any]) -> tuple[list[dict[str, Any]], list[tuple[str, float, str, str]]]:
    """Normalize `graph_engine.search_pages()` output `(ranked_rels, neighbors)` into hit dicts."""
    if isinstance(res, tuple) and len(res) == 2:
        ranked, neighbors = res
    else:
        ranked, neighbors = (res or []), []
    hits: list[dict[str, Any]] = []
    for item in ranked:
        if isinstance(item, dict):
            rel = str(item.get("rel") or "")
            if rel:
                hits.append(item)
        else:
            rel = str(item or "")
            if rel:
                meta = idx.get(rel, {}) if isinstance(idx, dict) else {}
                hits.append({
                    "rel": rel,
                    "title": meta.get("title", ""),
                    "summary": meta.get("summary", ""),
                    "verified": meta.get("verified", ""),
                })
    return hits, list(neighbors or [])


def _tool_atlas_find(brain: str, args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    if not query:
        raise ValueError("Missing required parameter: query")
    limit = max(1, min(30, int(args.get("limit") or 8)))
    idx = graph_engine.sync_index(brain)
    vocab = graph_engine.load_tag_vocab(brain)
    raw = graph_engine.search_pages(brain, query.split(), idx=idx, tag_vocab_map=vocab, limit=limit)
    hits, neighbors = _unpack_search_hits(raw, idx)
    safe_hits = [h for h in hits if not _is_forbidden_ref(h.get("rel", ""))]
    if not safe_hits:
        return _tool_result_text(f"No matching Atlas pages found for: {query}")
    lines = [f"Atlas search results for `{query}` ({len(safe_hits)} hit(s)):"]
    for i, h in enumerate(safe_hits, start=1):
        rel = h.get("rel", "")
        summ = (h.get("summary") or "").strip()
        ver = f" [verified: {h['verified']}]" if h.get("verified") else ""
        lines.append(f"{i}. `{rel}`{ver}" + (f" — {summ}" if summ else ""))
    safe_nb = [nb for nb in neighbors if isinstance(nb, (tuple, list)) and len(nb) >= 1 and not _is_forbidden_ref(nb[0])]
    if safe_nb:
        lines.append("1-hop related: " + ", ".join(f"`{nb[0]}`" for nb in safe_nb[:3]))
    return _tool_result_text("\n".join(lines))


def _tool_atlas_context(brain: str, args: dict[str, Any]) -> dict[str, Any]:
    page = str(args.get("page") or "").strip()
    if not page:
        raise ValueError("Missing required parameter: page")
    if _is_forbidden_ref(page):
        return _tool_result_text("Access denied: `_atlas/` and `_secrets/` are protected.", is_error=True)
    hops = max(0, min(2, int(args.get("hops") if args.get("hops") is not None else 1)))
    budget = max(1000, min(48000, int(args.get("budget") or 16000)))
    idx = graph_engine.sync_index(brain)
    vocab = graph_engine.load_tag_vocab(brain)
    dossier = graph_engine.build_context_dossier(brain, page, hops=hops, budget=budget, tag_vocab_map=vocab, idx=idx)
    if isinstance(dossier, dict):
        if dossier.get("error"):
            return _tool_result_text(str(dossier["error"]), is_error=True)
        return _tool_result_text(str(dossier.get("markdown") or dossier.get("text") or json.dumps(dossier, ensure_ascii=False)))
    return _tool_result_text(str(dossier))


def _tool_atlas_where(brain: str, args: dict[str, Any]) -> dict[str, Any]:
    topic = str(args.get("topic") or "").strip()
    if not topic:
        raise ValueError("Missing required parameter: topic")
    idx = graph_engine.sync_index(brain)
    vocab = graph_engine.load_tag_vocab(brain)
    raw = graph_engine.search_pages(brain, topic.split(), idx=idx, tag_vocab_map=vocab, limit=5)
    all_hits, _ = _unpack_search_hits(raw, idx)
    hits = [
        h for h in all_hits
        if not _is_forbidden_ref(h.get("rel", "")) and not str(h.get("rel", "")).startswith("journal/")
    ]
    # Discover canonical areas/<group>/ hubs
    hubs: list[str] = []
    areas_dir = os.path.join(brain, "areas")
    if os.path.isdir(areas_dir):
        for name in sorted(os.listdir(areas_dir)):
            if os.path.isdir(os.path.join(areas_dir, name)) and not name.startswith((".", "_")):
                hubs.append(f"areas/{name}/")

    lines = [f"Filing recommendation for `{topic}`:"]
    if hits:
        lines.append("Existing candidate pages to extend:")
        for h in hits[:4]:
            summ = f" — {h['summary']}" if h.get("summary") else ""
            lines.append(f"  - `{h['rel']}`{summ}")
    else:
        lines.append("No existing page directly matches; create a new page in a canonical folder.")
    if hubs:
        lines.append("Canonical area folders: " + ", ".join(f"`{h}`" for h in hubs))
    else:
        lines.append("Canonical folders: `areas/<group>/`, `howto/`, `projects/<name>/`, `people/`, `self/`.")
    return _tool_result_text("\n".join(lines))


def _collect_cal_and_tasks(brain: str, days: int = 14, include_done: bool = False) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    idx = graph_engine.sync_index(brain)

    def _parse_cal_line(raw: str, rel: str, today: dt.date, default_kind: str = "event") -> dict[str, Any] | None:
        item = cal_engine.parse_timeline_line(raw, rel=rel, today=today, default_kind=default_kind)
        if not item:
            return None
        if isinstance(item.get("start_date"), dt.date):
            item["start"] = item["start_date"]
        if isinstance(item.get("end_date"), dt.date):
            item["end"] = item["end_date"]
        return item

    cal_items = graph_engine.collect_calendar_items(
        brain, idx, _parse_cal_line, days=days, include_done=include_done,
    )
    open_todos = graph_engine.collect_open_todos(
        brain, cal_engine.strip_sync_comment, include_done=include_done,
    )
    actionable = graph_engine.collect_actionable_tasks(cal_items, open_todos)
    return cal_items, open_todos, actionable


def _tool_atlas_calendar(brain: str, args: dict[str, Any]) -> dict[str, Any]:
    days = max(1, min(90, int(args.get("days") or 14)))
    include_done = bool(args.get("include_done", False))
    cal_items, open_todos, _ = _collect_cal_and_tasks(brain, days=days, include_done=include_done)
    lines = [f"Atlas Calendar (next {days} days · {len(cal_items)} timeline item(s), {len(open_todos)} undated to-do(s)):"]
    for it in cal_items[:40]:
        d_s = it["start"].isoformat() if isinstance(it.get("start"), dt.date) else str(it.get("start") or "")
        t_s = f" {it['time']}" if it.get("time") else ""
        st_m = "x" if it.get("status") == "done" else ("-" if it.get("status") == "skipped" else " ")
        lines.append(f"  - [{st_m}] {d_s}{t_s} [{it.get('kind', 'event')}] {it.get('what', '')}")
    if open_todos:
        lines.append("Undated Open To-Dos:")
        for td in open_todos[:15]:
            lines.append(f"  - [ ] [{td.get('prio', 'med')}] {td.get('what', '')} ({td.get('rel', 'calendar/README.md')})")
    return _tool_result_text("\n".join(lines))


def _resolve_mcp_task(actionable: list[dict[str, Any]], target: str) -> dict[str, Any] | None:
    t = str(target or "").strip()
    if not t:
        return None
    if t.isdigit():
        idx = int(t)
        if 1 <= idx <= len(actionable):
            return actionable[idx - 1]
        return None
    t_low = t.lower()
    for item in actionable:
        if t_low in str(item.get("what") or "").lower():
            return item
    return None


def _tool_atlas_todo(brain: str, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "list").strip().lower()
    if action not in ("list", "add", "done", "move", "unschedule", "skip"):
        raise ValueError(f"Unsupported todo action: {action}")
    target = str(args.get("target") or "").strip()
    to_spec = str(args.get("to") or "").strip()
    title = str(args.get("title") or "").strip()
    execute = bool(args.get("execute", False))

    if _is_forbidden_ref(target) or _is_forbidden_ref(title):
        return _tool_result_text("Access denied: protected path reference.", is_error=True)

    _, _, actionable = _collect_cal_and_tasks(brain, days=30, include_done=False)

    if action == "list":
        if not actionable:
            return _tool_result_text("No open Atlas to-dos.")
        lines = [f"Open Atlas To-Dos ({len(actionable)}):"]
        for i, item in enumerate(actionable[:30], start=1):
            d_s = str(item.get("date") or "").strip() or (
                item["start"].isoformat() if isinstance(item.get("start"), dt.date) else "undated"
            )
            lines.append(f"  #{i} [{d_s}] {item.get('what', '')} ({item.get('rel', 'calendar/README.md')})")
        return _tool_result_text("\n".join(lines))

    if action == "add":
        task_text = title or target
        if len(task_text) < 2:
            raise ValueError("Missing required parameter: title (for action='add')")
        if not execute:
            return _tool_result_text(
                f"[DRY-RUN] Would add todo '{task_text}'" + (f" scheduled for `{to_spec}`" if to_spec else " (undated)")
                + ". Re-run with `execute: true` to persist."
            )
        res = cal_engine.add_todo_in_brain(brain, text=task_text, target_date_spec=to_spec or None)
        return _tool_result_text(json.dumps(res, ensure_ascii=False), is_error=not bool(res.get("ok")))

    task = _resolve_mcp_task(actionable, target)
    if task is None:
        return _tool_result_text(f"Task not found for target: `{target}`", is_error=True)
    rel = str(task.get("rel") or "calendar/README.md")
    if _is_forbidden_ref(rel):
        return _tool_result_text("Access denied: target file is outside writable calendar scope.", is_error=True)
    line_no = task.get("line")
    what = str(task.get("what") or "")

    if not execute:
        return _tool_result_text(
            f"[DRY-RUN] Would run `{action}` on `{what}` ({rel}:{line_no})"
            + (f" -> `{to_spec}`" if to_spec else "")
            + ". Re-run with `execute: true` to persist."
        )

    if action in ("done", "skip"):
        st = "done" if action == "done" else "skipped"
        res = cal_engine.toggle_todo_in_brain(brain, rel, line_no=line_no, what=what, target_status=st)
    elif action == "move":
        if not to_spec:
            raise ValueError("Missing required parameter: to (target date for action='move')")
        res = cal_engine.reschedule_task_in_brain(brain, rel, target_date_spec=to_spec, line_no=line_no, what=what)
    else:  # unschedule
        res = cal_engine.unschedule_todo_in_brain(brain, rel, line_no=line_no, what=what)
    return _tool_result_text(json.dumps(res, ensure_ascii=False), is_error=not bool(res.get("ok")))


def handle_request(req_obj: Any, root: str, brain: str) -> dict[str, Any] | None:
    """Process one decoded JSON-RPC 2.0 request dict and return a response dict (or `None` for notifications)."""
    if not isinstance(req_obj, dict):
        return _jsonrpc_err(None, ERR_INVALID_REQUEST, "Invalid Request: expected JSON object")
    method = req_obj.get("method")
    is_notification = "id" not in req_obj
    req_id = req_obj.get("id")
    if not isinstance(method, str) or not method.strip():
        return None if is_notification else _jsonrpc_err(req_id, ERR_INVALID_REQUEST, "Invalid Request: missing method")

    # Notifications require no response per JSON-RPC 2.0 / MCP spec
    if method.startswith("notifications/"):
        return None

    if method == "initialize":
        return _jsonrpc_ok(req_id, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO,
        })
    if method == "ping":
        return _jsonrpc_ok(req_id, {})
    if method == "tools/list":
        return _jsonrpc_ok(req_id, {"tools": TOOL_DEFINITIONS})
    if method == "tools/call":
        params = req_obj.get("params")
        if not isinstance(params, dict):
            return _jsonrpc_err(req_id, ERR_INVALID_PARAMS, "Invalid params: expected object")
        t_name = str(params.get("name") or "").strip()
        t_args = params.get("arguments")
        if t_args is None:
            t_args = {}
        if not isinstance(t_args, dict):
            return _jsonrpc_err(req_id, ERR_INVALID_PARAMS, "Invalid params: arguments must be an object")

        dispatch = {
            "atlas_find": _tool_atlas_find,
            "atlas_context": _tool_atlas_context,
            "atlas_where": _tool_atlas_where,
            "atlas_calendar": _tool_atlas_calendar,
            "atlas_todo": _tool_atlas_todo,
        }
        fn = dispatch.get(t_name)
        if fn is None:
            return _jsonrpc_err(req_id, ERR_INVALID_PARAMS, f"Unknown tool: {t_name}")
        try:
            res = fn(brain, t_args)
            return _jsonrpc_ok(req_id, res)
        except ValueError as exc:
            return _jsonrpc_err(req_id, ERR_INVALID_PARAMS, str(exc))
        except Exception as exc:
            return _jsonrpc_err(req_id, ERR_INTERNAL, f"Tool execution error: {exc}")

    return None if is_notification else _jsonrpc_err(req_id, ERR_METHOD_NOT_FOUND, f"Method not found: {method}")


def serve_stdio(root: str, brain: str, stdin: Any = None, stdout: Any = None) -> int:
    """Run the Atlas MCP JSON-RPC 2.0 stdio loop (newline-delimited JSON or byte-accurate Content-Length framing)."""
    inp = stdin if stdin is not None else (getattr(sys.stdin, "buffer", None) or sys.stdin)
    out = stdout if stdout is not None else sys.stdout

    while True:
        raw_line_orig = inp.readline()
        if not raw_line_orig:
            break
        raw_line = raw_line_orig.decode("utf-8", errors="replace") if isinstance(raw_line_orig, bytes) else raw_line_orig
        line = raw_line.strip()
        if not line:
            continue
        # Support optional LSP-style Content-Length framing (byte-accurate for UTF-8 streams)
        if line.lower().startswith("content-length:"):
            try:
                length = int(line.split(":", 1)[1].strip())
            except ValueError:
                continue
            while True:
                hdr = inp.readline()
                if not hdr or (isinstance(hdr, bytes) and hdr in (b"\r\n", b"\n")) or (isinstance(hdr, str) and not hdr.strip()):
                    break
            if isinstance(raw_line_orig, bytes):
                body_raw = inp.read(length)
                body = body_raw.decode("utf-8", errors="replace") if isinstance(body_raw, bytes) else str(body_raw or "")
            else:
                # Byte-accurate reading on text streams (e.g. io.StringIO) so multi-byte UTF-8 frames never over-read the next header
                chars: list[str] = []
                got_bytes = 0
                while got_bytes < length:
                    ch = inp.read(1)
                    if not ch:
                        break
                    chars.append(ch)
                    got_bytes += len(ch.encode("utf-8"))
                body = "".join(chars)
            line = body.strip()
            if not line:
                continue

        try:
            req = json.loads(line)
        except ValueError as exc:
            resp = _jsonrpc_err(None, ERR_PARSE, f"Parse error: {exc}")
        else:
            resp = handle_request(req, root, brain)

        if resp is not None:
            out.write(json.dumps(resp, ensure_ascii=False) + "\n")
            if hasattr(out, "flush"):
                out.flush()
    return 0
