#!/usr/bin/env python3
"""Unit tests for Atlas v2.0.0 standalone Pure-Stdlib platform modules:
  1. `mcp_server.py` (JSON-RPC 2.0 stdio handshake, 5 tools, error codes, security confinement)
  2. `inbox_bridge.py` (WebDAV PROPFIND + HTTP Relay mocks, XXE guard, SHA-256 dedup, path traversal, media stubs)
  3. `consolidation_engine.py` (Sleep-Time Journal consolidation, hot pages, monthly rollups, Bi-Temporal Conflict Scanner)

100% synthetic/anonymized fixtures; Python 3 standard library only.
"""
from __future__ import annotations

import base64
import datetime as dt
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.dont_write_bytecode = True

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS_DIR = os.path.join(REPO, "core", "tools")
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

from atlas_lib import consolidation_engine as ce_cons  # noqa: E402
from atlas_lib import inbox_bridge as ib  # noqa: E402
from atlas_lib import mcp_server as mcp  # noqa: E402


def _write_text(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)


class TestV200MCPServer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="atlas-v200-mcp-")
        self.brain = os.path.join(self.tmp, "brain")
        os.makedirs(os.path.join(self.brain, "areas", "finance"), exist_ok=True)
        os.makedirs(os.path.join(self.brain, "calendar"), exist_ok=True)
        os.makedirs(os.path.join(self.brain, "_secrets"), exist_ok=True)
        _write_text(
            os.path.join(self.brain, "areas", "finance", "electricity.md"),
            "---\nsummary: Home electricity contract details\ntags: [finance, contract]\nverified: 2026-11-20\n---\n"
            "# Electricity Contract\n\n- **Monthly Fee:** 95 EUR\n",
        )
        _write_text(
            os.path.join(self.brain, "calendar", "README.md"),
            "---\nsummary: Atlas calendar\ntags: [calendar]\n---\n# Calendar\n\n"
            "## Timeline\n\n"
            f"- [ ] {(dt.date.today() + dt.timedelta(days=2)).isoformat()} [todo] Review electricity tariff\n\n"
            "## Open To-Dos\n\n"
            "- [ ] [med] Check meter reading\n",
        )
        _write_text(os.path.join(self.brain, "_secrets", "dummy.env"), "SECRET_TOKEN=topsecret\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_mcp_handshake_stdio_and_error_codes(self):
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 4, "method": "unknown/method"},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "no_such_tool", "arguments": {}}},
        ]
        stdin = io.StringIO("\n".join(json.dumps(r) for r in reqs) + "\n{bad-json\n")
        stdout = io.StringIO()
        rc = mcp.serve_stdio(self.tmp, self.brain, stdin=stdin, stdout=stdout)
        self.assertEqual(rc, 0)

        resps = [json.loads(ln) for ln in stdout.getvalue().splitlines() if ln.strip()]
        # 5 responses for ids 1..5 + 1 parse error (notifications/initialized emits NO response!)
        self.assertEqual(len(resps), 6)
        self.assertEqual(resps[0]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(resps[1]["result"], {})
        tool_names = [t["name"] for t in resps[2]["result"]["tools"]]
        self.assertEqual(tool_names, ["atlas_find", "atlas_context", "atlas_where", "atlas_calendar", "atlas_todo"])
        self.assertEqual(resps[3]["error"]["code"], mcp.ERR_METHOD_NOT_FOUND)
        self.assertEqual(resps[4]["error"]["code"], mcp.ERR_INVALID_PARAMS)
        self.assertEqual(resps[5]["error"]["code"], mcp.ERR_PARSE)

    def test_mcp_five_tools_security_and_dryrun_gate(self):
        # 1. atlas_find
        r_find = mcp.handle_request(
            {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "atlas_find", "arguments": {"query": "electricity"}}},
            self.tmp, self.brain,
        )
        txt_find = r_find["result"]["content"][0]["text"]
        self.assertIn("areas/finance/electricity.md", txt_find)

        # 2. atlas_context (valid + security block on _secrets)
        r_ctx = mcp.handle_request(
            {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "atlas_context", "arguments": {"page": "areas/finance/electricity.md"}}},
            self.tmp, self.brain,
        )
        self.assertIn("95 EUR", r_ctx["result"]["content"][0]["text"])
        r_sec = mcp.handle_request(
            {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "atlas_context", "arguments": {"page": "_secrets/dummy.env"}}},
            self.tmp, self.brain,
        )
        self.assertTrue(r_sec["result"].get("isError"))
        self.assertNotIn("topsecret", r_sec["result"]["content"][0]["text"])

        # 3. atlas_where
        r_where = mcp.handle_request(
            {"jsonrpc": "2.0", "id": 13, "method": "tools/call", "params": {"name": "atlas_where", "arguments": {"topic": "electricity"}}},
            self.tmp, self.brain,
        )
        self.assertIn("areas/finance/", r_where["result"]["content"][0]["text"])

        # 4. atlas_calendar
        r_cal = mcp.handle_request(
            {"jsonrpc": "2.0", "id": 14, "method": "tools/call", "params": {"name": "atlas_calendar", "arguments": {"days": 14}}},
            self.tmp, self.brain,
        )
        self.assertIn("Review electricity tariff", r_cal["result"]["content"][0]["text"])

        # 5. atlas_todo: list -> dry-run add (no mutation!) -> execute=True add -> execute=True done
        r_list = mcp.handle_request(
            {"jsonrpc": "2.0", "id": 15, "method": "tools/call", "params": {"name": "atlas_todo", "arguments": {"action": "list"}}},
            self.tmp, self.brain,
        )
        self.assertIn("Review electricity tariff", r_list["result"]["content"][0]["text"])

        r_dry = mcp.handle_request(
            {"jsonrpc": "2.0", "id": 16, "method": "tools/call", "params": {"name": "atlas_todo", "arguments": {"action": "add", "title": "Buy bike lube", "to": "tomorrow", "execute": False}}},
            self.tmp, self.brain,
        )
        self.assertIn("DRY-RUN", r_dry["result"]["content"][0]["text"])
        with open(os.path.join(self.brain, "calendar", "README.md"), encoding="utf-8") as fh:
            self.assertNotIn("Buy bike lube", fh.read())

        r_add = mcp.handle_request(
            {"jsonrpc": "2.0", "id": 17, "method": "tools/call", "params": {"name": "atlas_todo", "arguments": {"action": "add", "title": "Buy bike lube", "to": "tomorrow", "execute": True}}},
            self.tmp, self.brain,
        )
        self.assertFalse(r_add["result"].get("isError", False))
        with open(os.path.join(self.brain, "calendar", "README.md"), encoding="utf-8") as fh:
            self.assertIn("Buy bike lube", fh.read())


class TestV200InboxBridge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="atlas-v200-inbox-")
        self.brain = os.path.join(self.tmp, "brain")
        os.makedirs(os.path.join(self.brain, "inbox"), exist_ok=True)
        self.deleted_paths: list[str] = []
        self.acked_ids: list[str] = []
        self.xxe_mode = False

        test_case = self

        class _MockHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_PROPFIND(self):
                if test_case.xxe_mode:
                    body = b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><d:multistatus xmlns:d="DAV:"/>'
                else:
                    body = (
                        b'<?xml version="1.0" encoding="utf-8"?>'
                        b'<d:multistatus xmlns:d="DAV:">'
                        b'<d:response><d:href>/dav/</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat></d:response>'
                        b'<d:response><d:href>/dav/voice_note.m4a</d:href><d:propstat><d:prop><d:resourcetype/></d:prop></d:propstat></d:response>'
                        b'<d:response><d:href>/dav/..%2F..%2Fevil.txt</d:href><d:propstat><d:prop><d:resourcetype/></d:prop></d:propstat></d:response>'
                        b'</d:multistatus>'
                    )
                self.send_response(207)
                self.send_header("Content-Type", "application/xml")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path.startswith("/api/inbox/pull"):
                    if self.headers.get("Authorization") != "Bearer test-relay-tok":
                        self.send_response(401)
                        self.end_headers()
                        return
                    payload = {
                        "items": [
                            {"id": "cap-1", "filename": "../../.secret_note.md", "content": "# Quick Idea\nTest capture.\n"},
                            {"id": "cap-2", "filename": "receipt.jpg", "content_b64": base64.b64encode(b"\xff\xd8\xff\xe0JPGDATA").decode("ascii"), "note": "Bike shop receipt"},
                        ]
                    }
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if self.path == "/dav/voice_note.m4a":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"FAKE-M4A-AUDIO-STREAM-BYTES")
                    return
                if "evil.txt" in self.path:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"Attempted traversal content")
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                if self.path == "/api/inbox/ack":
                    ln = int(self.headers.get("Content-Length") or 0)
                    data = json.loads(self.rfile.read(ln).decode("utf-8"))
                    test_case.acked_ids.extend(data.get("ids") or [])
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"ok":true}')
                    return
                self.send_response(404)
                self.end_headers()

            def do_DELETE(self):
                test_case.deleted_paths.append(self.path)
                self.send_response(204)
                self.end_headers()

        self.srv = HTTPServer(("127.0.0.1", 0), _MockHandler)
        self.port = self.srv.server_address[1]
        self.thr = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thr.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_webdav_pull_dedup_media_stub_traversal_and_xxe_guard(self):
        dav_url = f"http://127.0.0.1:{self.port}/dav/"
        # 1. Dry-run pulls nothing to disk and deletes nothing remotely
        res_dry = ib.pull_inbox_captures(self.brain, source="webdav", url=dav_url, execute=False, today=dt.date(2026, 11, 29))
        self.assertTrue(res_dry["ok"], res_dry)
        self.assertTrue(res_dry["dry_run"])
        self.assertEqual(res_dry["pulled"], 2)
        self.assertEqual(os.listdir(os.path.join(self.brain, "inbox")), [])
        self.assertEqual(self.deleted_paths, [])

        # 2. Execute without ack=True writes safely into inbox/ (traversal neutralized!) + audio .md stub, NEVER deletes remote
        res_ex = ib.pull_inbox_captures(self.brain, source="webdav", url=dav_url, execute=True, ack=False, today=dt.date(2026, 11, 29))
        self.assertTrue(res_ex["ok"], res_ex)
        self.assertEqual(res_ex["pulled"], 2)
        self.assertEqual(self.deleted_paths, [])
        inbox_files = set(os.listdir(os.path.join(self.brain, "inbox")))
        self.assertIn("voice_note.m4a", inbox_files)
        self.assertIn("voice_note.md", inbox_files)
        self.assertIn("evil.txt", inbox_files)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "evil.txt")))

        # 3. Second pull skips both via SHA-256 deduplication!
        res_dup = ib.pull_inbox_captures(self.brain, source="webdav", url=dav_url, execute=True, today=dt.date(2026, 11, 29))
        self.assertEqual(res_dup["pulled"], 0)
        self.assertEqual(res_dup["skipped_dup"], 2)

        # 4. XXE / DOCTYPE guard blocks malicious XML cleanly
        self.xxe_mode = True
        res_xxe = ib.pull_inbox_captures(self.brain, source="webdav", url=dav_url, execute=True)
        self.assertFalse(res_xxe["ok"])
        self.assertTrue(any("DOCTYPE" in e or "DTD" in e for e in res_xxe["errors"]))

    def test_relay_pull_sanitize_dotfile_config_0600_and_explicit_ack(self):
        env_p = ib.save_inbox_config(self.brain, {
            "ATLAS_INBOX_RELAY_URL": f"http://127.0.0.1:{self.port}",
            "ATLAS_INBOX_TOKEN": "test-relay-tok",
        })
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.stat(env_p).st_mode), 0o600)

        res = ib.pull_inbox_captures(self.brain, source="auto", execute=True, ack=True, today=dt.date(2026, 11, 29))
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["source"], "relay")
        self.assertEqual(res["pulled"], 2)
        self.assertEqual(res["acked"], 2)
        self.assertEqual(self.acked_ids, ["cap-1", "cap-2"])
        inbox_files = set(os.listdir(os.path.join(self.brain, "inbox")))
        # Leading dot & path traversal stripped from `../../.secret_note.md` -> `secret_note.md`
        self.assertIn("secret_note.md", inbox_files)
        self.assertIn("receipt.jpg", inbox_files)
        self.assertIn("receipt.md", inbox_files)
        with open(os.path.join(self.brain, "inbox", "receipt.md"), encoding="utf-8") as fh:
            self.assertIn("Bike shop receipt", fh.read())


class TestV200ConsolidationAndConflictScanner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="atlas-v200-cons-")
        self.brain = os.path.join(self.tmp, "brain")
        os.makedirs(os.path.join(self.brain, "journal", "2026"), exist_ok=True)
        os.makedirs(os.path.join(self.brain, "areas", "hardware"), exist_ok=True)
        os.makedirs(os.path.join(self.brain, "areas", "cycling"), exist_ok=True)
        os.makedirs(os.path.join(self.brain, "areas", "contracts"), exist_ok=True)
        os.makedirs(os.path.join(self.brain, "howto"), exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_sleep_time_consolidation_hot_pages_decisions_and_monthly_rollups(self):
        today = dt.date(2026, 11, 29)
        _write_text(
            os.path.join(self.brain, "areas", "hardware", "workstation.md"),
            "---\nsummary: Main workstation\ntags: [tech]\nverified: 2026-11-10\n---\n# Workstation\n",
        )
        # 3 recent daily logs touching workstation.md -> Hot Page (>= 3 entries) + unconsolidated decision
        for idx, day_off in enumerate((2, 5, 8)):
            d_iso = (today - dt.timedelta(days=day_off)).isoformat()
            _write_text(
                os.path.join(self.brain, "journal", "2026", f"{d_iso}.md"),
                f"# {d_iso} · Log\n\n"
                f"- 10:00 · — · Updated GPU fan curve #{idx} in [workstation.md](../../areas/hardware/workstation.md)\n"
                + ("- 12:00 · — · Entschieden: ab sofort Standard-Energieplan Ausbalanciert für [workstation.md](../../areas/hardware/workstation.md)\n" if idx == 0 else "")
                + "- 14:00 · — · nothing new\n",
            )
        # 2 old daily logs (>45d) in 2026-09 -> Monthly Rollup candidate!
        for d_old in ("2026-09-10", "2026-09-18"):
            _write_text(
                os.path.join(self.brain, "journal", "2026", f"{d_old}.md"),
                f"# {d_old} · Log\n\n- 09:00 · — · Old entry\n",
            )

        dossier = ce_cons.build_consolidation_dossier(self.brain, days=30, today=today)
        self.assertEqual(dossier["journal_files_scanned"], 3)
        self.assertEqual(len(dossier["hot_pages"]), 1)
        self.assertEqual(dossier["hot_pages"][0]["page"], "areas/hardware/workstation.md")
        self.assertGreaterEqual(dossier["hot_pages"][0]["count"], 3)
        self.assertTrue(dossier["hot_pages"][0]["stale_vs_journal"])
        self.assertGreaterEqual(len(dossier["unconsolidated_decisions"]), 1)
        self.assertEqual(len(dossier["rollup_candidates"]), 1)
        self.assertEqual(dossier["rollup_candidates"][0]["month"], "2026-09")

        md = ce_cons.format_consolidation_markdown(dossier)
        self.assertIn("areas/hardware/workstation.md", md)
        self.assertIn("2026-09", md)

    def test_bitemporal_conflict_scanner_detects_real_conflicts_and_skips_superseded(self):
        # 1. Windows Power Plan conflict (1-hop linked, ignores comparative "... als Ultimative Leistung")
        _write_text(
            os.path.join(self.brain, "areas", "hardware", "gaming.md"),
            "---\nsummary: Gaming config\ntags: [tech]\nverified: 2026-11-23\nrelated: [../../howto/booster.md]\n---\n"
            "# Gaming\n\n1. **Windows Energieplan:** Erzwingt **Ultimative Leistung** (`069e8fa7`).\n",
        )
        _write_text(
            os.path.join(self.brain, "howto", "booster.md"),
            "---\nsummary: Booster guide\ntags: [tech]\nverified: 2026-11-24\nrelated: [../areas/hardware/gaming.md]\n---\n"
            "# Booster\n\n1. Schaltet Windows auf den Energieplan **Ausbalanciert** (kühler als *Ultimative Leistung*).\n",
        )
        # 2. FTP Watt conflict (linked cycling pages)
        _write_text(
            os.path.join(self.brain, "areas", "cycling", "training.md"),
            "---\nsummary: Training plan\ntags: [sport]\nverified: 2026-11-08\nrelated: [profile_ref.md]\n---\n"
            "# Training\n\n- Aktuelle **FTP:** 290 W\n",
        )
        _write_text(
            os.path.join(self.brain, "areas", "cycling", "profile_ref.md"),
            "---\nsummary: Profile\ntags: [sport]\nverified: 2026-11-22\n---\n"
            "# Profile\n\n| Metric | Value |\n|---|---|\n| **FTP (Cycling)** | 305 W |\n",
        )
        # 3. Currency & Notice Period conflict across linked contract pages
        _write_text(
            os.path.join(self.brain, "areas", "contracts", "isp_summary.md"),
            "---\nsummary: ISP summary\ntags: [contract]\nverified: 2026-10-01\nrelated: [isp_detail.md]\n---\n"
            "# ISP\n\n- **Monatsbeitrag:** 44,99 €\n- **Kündigungsfrist:** 3 Monate\n",
        )
        _write_text(
            os.path.join(self.brain, "areas", "contracts", "isp_detail.md"),
            "---\nsummary: ISP detail\ntags: [contract]\nverified: 2026-11-15\n---\n"
            "# ISP\n\n- **Monatsbeitrag:** 39,99 €\n- **Kündigungsfrist:** 1 Monat\n",
        )
        # 4. Historicized page with `superseded_by:` MUST be ignored!
        _write_text(
            os.path.join(self.brain, "areas", "contracts", "isp_old_2024.md"),
            "---\nsummary: Old 2024 ISP\ntags: [contract]\nverified: 2024-05-01\nsuperseded_by: areas/contracts/isp_detail.md\nrelated: [isp_detail.md]\n---\n"
            "# Old ISP\n\n- **Monatsbeitrag:** 59,99 €\n- **Kündigungsfrist:** 6 Monate\n",
        )

        cands = ce_cons.scan_fact_conflicts(self.brain, limit=50)
        by_type = {c["metric_type"]: c for c in cands}
        self.assertIn("power_plan", by_type, cands)
        self.assertIn("cycling_threshold", by_type, cands)
        self.assertIn("currency", by_type, cands)
        self.assertIn("notice_period", by_type, cands)

        # Superseded page MUST NEVER appear in any conflict!
        for c in cands:
            self.assertNotIn("areas/contracts/isp_old_2024.md", c["entity_pages"])

        # Newer verified date comes first in `values`
        pp_vals = by_type["power_plan"]["values"]
        self.assertEqual(pp_vals[0]["page"], "howto/booster.md")
        self.assertEqual(pp_vals[0]["value"], "Ausbalanciert")
        self.assertEqual(pp_vals[1]["value"], "Ultimative Leistung")

        md = ce_cons.format_conflicts_scan_markdown(cands)
        self.assertIn("NEWER", md)
        self.assertIn("OLDER", md)
        self.assertIn("Ultimative Leistung", md)


if __name__ == "__main__":
    unittest.main(verbosity=2)
