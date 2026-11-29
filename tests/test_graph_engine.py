"""Direct unit tests for `core/tools/atlas_lib/graph_engine.py` (Python 3 stdlib only)."""
import datetime as dt
import os
import shutil
import stat
import sys
import time
import unittest

sys.dont_write_bytecode = True

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS_DIR = os.path.join(REPO_ROOT, "core", "tools")
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

from atlas_lib import graph_engine  # noqa: E402

UNIT_BASE = os.path.join(os.path.expanduser("~"), ".atlas-tests")


def _rmtree(path):
    def unlock(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    if os.path.exists(path):
        shutil.rmtree(path, onerror=unlock)


class GraphEngineUnit(unittest.TestCase):
    def setUp(self):
        os.makedirs(UNIT_BASE, exist_ok=True)
        self.brain = os.path.join(UNIT_BASE, f"unit-{self._testMethodName}-{int(time.time() * 1000)}")
        os.makedirs(self.brain, exist_ok=True)

    def tearDown(self):
        _rmtree(self.brain)

    def write_page(self, rel, content):
        full = os.path.join(self.brain, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        return full

    def test_code_masking_headings_and_wikilink_compilation(self):
        self.write_page(
            "people/erika-beispiel.md",
            "---\nsummary: Steuerberaterin\ntags: [person]\naliases: [Kanzlei Beispiel]\n---\n"
            "# Erika Beispiel\n\n"
            "```python\n# Fake Heading Inside Code\nmatrix = [[1, 2], [3, 4]]\n```\n\n"
            "## Honorar & Fristen\n\nStundensatz vereinbart.\n",
        )
        src_text = (
            "---\nsummary: Einkommensteuer\ntags: [finance]\n---\n"
            "# Steuer 2026\n\n"
            "Rückfragen gehen an [[Erika Beispiel#Honorar & Fristen|Steuerkanzlei]].\n"
            "Inline code `[[Erika Beispiel]]` and `[broken](nope.md)` must stay untouched.\n\n"
            "~~~bash\n# Another fake heading\necho \"[[Erika Beispiel]]\" [bad](missing.md)\n~~~\n"
        )
        self.write_page("areas/steuern/erklaerung.md", src_text)

        idx = graph_engine.sync_index(self.brain)
        conn = graph_engine.open_graph_db(self.brain)
        try:
            anchors = [
                r["anchor"]
                for r in conn.execute("SELECT anchor FROM headings WHERE rel = 'people/erika-beispiel.md'")
            ]
        finally:
            conn.close()

        self.assertIn("erika-beispiel", anchors)
        self.assertIn("honorar-fristen", anchors)
        self.assertNotIn("fake-heading-inside-code", anchors)

        rels = {
            "people/erika-beispiel.md": os.path.join(self.brain, "people/erika-beispiel.md"),
            "areas/steuern/erklaerung.md": os.path.join(self.brain, "areas/steuern/erklaerung.md"),
        }
        res = graph_engine.validate_and_analyze_brain(self.brain, os.path.dirname(self.brain), rels, idx=idx)
        self.assertEqual(res["broken"], [])
        self.assertEqual(res["broken_anchors"], [])
        self.assertEqual(res["wikilink_count"], 1)

        compiled, count = res["wikilink_files"]["areas/steuern/erklaerung.md"]
        self.assertEqual(count, 1)
        self.assertIn("[Steuerkanzlei](../../people/erika-beispiel.md#honorar-fristen)", compiled)
        self.assertIn("`[[Erika Beispiel]]`", compiled)
        self.assertIn('echo "[[Erika Beispiel]]" [bad](missing.md)', compiled)

    def test_dual_tokenizer_compounds_short_tokens_and_corrupt_db_self_heal(self):
        self.write_page(
            "areas/vertraege/mobilfunk.md",
            "---\nsummary: Mobilfunktarif O2\ntags: [contract]\n---\n"
            "# Mobilfunk\n\nNotiz zur Kundenrückgewinnung im Herbst sowie KV-Beitrag.\n",
        )
        graph_engine.sync_index(self.brain)

        # Compound substring via trigram + umlaut folding
        ranked_comp, _ = graph_engine.search_pages(self.brain, ["rückgewinnung"])
        self.assertEqual(ranked_comp, ["areas/vertraege/mobilfunk.md"])
        ranked_ascii, _ = graph_engine.search_pages(self.brain, ["rueckgewinnung"])
        self.assertEqual(ranked_ascii, ["areas/vertraege/mobilfunk.md"])

        # Short 2-char token search ("O2", "KV")
        ranked_o2, _ = graph_engine.search_pages(self.brain, ["O2"])
        self.assertEqual(ranked_o2, ["areas/vertraege/mobilfunk.md"])
        ranked_kv, _ = graph_engine.search_pages(self.brain, ["KV"])
        self.assertEqual(ranked_kv, ["areas/vertraege/mobilfunk.md"])

        # Corrupt SQLite file with garbage bytes -> must self-heal automatically without raising
        db_file = graph_engine.default_db_path(self.brain)
        with open(db_file, "wb") as fh:
            fh.write(b"NOT_A_VALID_SQLITE3_DATABASE_FILE_AT_ALL_0123456789")
        healed_idx = graph_engine.sync_index(self.brain)
        self.assertIn("areas/vertraege/mobilfunk.md", healed_idx)
        ranked_after, _ = graph_engine.search_pages(self.brain, ["rückgewinnung"])
        self.assertEqual(ranked_after, ["areas/vertraege/mobilfunk.md"])

    def test_specificity_1hop_ranking_and_hub_suppression(self):
        self.write_page("INDEX.md", "# Index\n\n- [Finanzen](areas/finanzen/README.md)\n")
        self.write_page(
            "areas/finanzen/README.md",
            "---\nsummary: Finanzen Hub\ntags: [finance]\n---\n# Finanzen\n\n- [Giro](giro.md)\n- [Depot](depot.md)\n",
        )
        self.write_page(
            "areas/finanzen/giro.md",
            "---\nsummary: Hauptkonto\ntags: [finance]\nrelated: [people/max-mustermann.md]\n---\n"
            "# Girokonto\n\nSiehe [Hub](README.md), [Index](../../INDEX.md) und [Depot](depot.md).\n",
        )
        self.write_page(
            "areas/finanzen/depot.md",
            "---\nsummary: Weltportfolio\ntags: [finance]\n---\n# Depot\n\nVerknüpft mit [A](a.md), [B](b.md), [C](c.md).\n",
        )
        for ch in ("a", "b", "c"):
            self.write_page(f"areas/finanzen/{ch}.md", f"---\nsummary: Sub {ch}\ntags: [finance]\n---\n# {ch}\n")
        self.write_page(
            "people/max-mustermann.md",
            "---\nsummary: Bankberater\ntags: [person]\n---\n# Max Mustermann\n",
        )

        graph_engine.sync_index(self.brain)
        neighbors = graph_engine.expand_1hop_neighbors(self.brain, ["areas/finanzen/giro.md"], max_neighbors=5)
        n_rels = [n[0] for n in neighbors]
        # Structural hubs (INDEX.md, areas/finanzen/README.md) must never appear
        self.assertNotIn("INDEX.md", n_rels)
        self.assertNotIn("areas/finanzen/README.md", n_rels)
        # Specific related low-degree leaf (`people/max-mustermann.md`) must outrank higher-degree body neighbor (`depot.md`)
        self.assertEqual(n_rels[0], "people/max-mustermann.md")
        self.assertIn("areas/finanzen/depot.md", n_rels)
        self.assertGreater(neighbors[0][1], neighbors[1][1])

    def test_linear_time_prose_masking_on_large_fenced_blocks_and_unclosed_backticks(self):
        import time
        # 75 KB page with 40 KB of fenced code blocks (blanked into whitespace + colons/dashes) + unclosed backticks:
        # previously triggered O(N^3) catastrophic regex backtracking (>180s CPU hang) in `mask_prose_for_mentions`.
        big_code = "```yaml\n" + ("  key_name: value-item-123\n" * 1600) + "```\n"
        unclosed_ticks = "``unclosed double tick " + ("`single` " * 400) + "\n"
        table_block = "| Col A | Col B |\n| :--- | ---: |\n| Erika Muster | 100 |\n"
        doc = "---\nsummary: Spec\ntags: [work]\n---\n# Große Spezifikation\n\n" + big_code + unclosed_ticks + table_block
        self.assertGreater(len(doc), 45_000)

        t0 = time.monotonic()
        masked = graph_engine.mask_prose_for_mentions(doc, mask_inline_code=True)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.25, f"mask_prose_for_mentions took {elapsed:.3f}s (expected <0.25s linear time)")
        self.assertEqual(len(masked), len(doc))
        self.assertIn("Erika Muster", masked)
        self.assertNotIn(":---", masked)
        self.assertNotIn("key_name", masked)

    def test_bm25_column_weights_title_outranks_body(self):
        self.write_page(
            "areas/tech/title-hit.md",
            "---\nsummary: Hardware overview\ntags: [tech]\n---\n# Photovoltaik\n\nKurze Notiz.\n",
        )
        self.write_page(
            "areas/tech/body-spam.md",
            "---\nsummary: Allgemeines Tagebuch\ntags: [tech]\n---\n# Notizen\n\n"
            + ("Photovoltaik im Text erwähnt. " * 12) + "\n",
        )
        graph_engine.sync_index(self.brain)
        ranked, _ = graph_engine.search_pages(self.brain, ["Photovoltaik"])
        self.assertEqual(ranked[0], "areas/tech/title-hit.md", ranked)

    def test_sqlite_lock_contention_does_not_delete_db(self):
        import sqlite3
        from unittest import mock

        self.write_page(
            "areas/notes/lock-test.md",
            "---\nsummary: Lock resilience\ntags: [work]\n---\n# Lock Test\n\nContent.\n",
        )
        graph_engine.sync_index(self.brain)
        db_file = graph_engine.default_db_path(self.brain)
        self.assertTrue(os.path.isfile(db_file))
        orig_ino = os.stat(db_file).st_ino

        # Simulate lock contention via OperationalError("database is locked"): DB file MUST NOT be deleted
        with mock.patch.object(graph_engine.sqlite3, "connect", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.OperationalError):
                graph_engine.open_graph_db(self.brain, db_path=db_file)
        self.assertTrue(os.path.isfile(db_file))
        self.assertEqual(os.stat(db_file).st_ino, orig_ino)

        # sync_index fails open to live disk scan on lock error without deleting index.sqlite
        with mock.patch.object(graph_engine, "open_graph_db", side_effect=sqlite3.OperationalError("database is locked")):
            idx = graph_engine.sync_index(self.brain, db_path=db_file)
        self.assertIn("areas/notes/lock-test.md", idx)
        self.assertTrue(os.path.isfile(db_file))
        self.assertEqual(os.stat(db_file).st_ino, orig_ino)

    def test_frontmatter_hash_in_quotes_and_scoped_tag_normalization(self):
        doc = (
            "---\n"
            'summary: "Issue #42 in C# parser"\n'
            "title: 'Notes #7 #tag'\n"
            "status: active # trailing comment should strip\n"
            "tags: [auto, kfz, Mobilität]\n"
            "aliases:\n"
            "  - kfz\n"
            "  - Mein Wagen\n"
            "due:\n"
            "  - 2027-01-15 kfz steuer prüfen\n"
            "---\n"
            "# Auto\n\n- kfz im Body bleibt unverändert.\n"
        )
        fm = graph_engine.parse_frontmatter(doc)
        self.assertEqual(fm["summary"], "Issue #42 in C# parser")
        self.assertEqual(fm["title"], "Notes #7 #tag")
        self.assertEqual(fm["status"], "active")

        new_doc, changed = graph_engine.normalize_frontmatter_tags(doc, {"kfz": "auto"})
        self.assertEqual(changed, [("kfz", "auto")])
        fm_after = graph_engine.parse_frontmatter(new_doc)
        self.assertEqual(fm_after["tags"], ["auto", "Mobilität"])
        # Aliases, due:, and body MUST remain completely untouched
        self.assertIn("  - kfz\n", new_doc)
        self.assertIn("2027-01-15 kfz steuer prüfen", new_doc)
        self.assertIn("- kfz im Body bleibt unverändert.", new_doc)

        # Block-list tags normalization + dedupe
        block_doc = (
            "---\n"
            "summary: Block tags\n"
            "tags:\n"
            "  - auto\n"
            "  - kfz\n"
            "aliases:\n"
            "  - kfz\n"
            "---\n# Test\n"
        )
        new_block, changed_b = graph_engine.normalize_frontmatter_tags(block_doc, {"kfz": "auto"})
        self.assertEqual(changed_b, [("kfz", "auto")])
        self.assertEqual(graph_engine.parse_frontmatter(new_block)["tags"], ["auto"])
        self.assertIn("aliases:\n  - kfz\n", new_block)

        # Multiline YAML folded (`>`) and literal (`|`) scalars + escaped quotes
        multi_doc = (
            "---\n"
            "name: test-skill\n"
            "description: >-\n"
            "  First line of description\n"
            "  second line here.\n"
            "notes: |\n"
            "  Alpha\n"
            "  Beta\n"
            'summary: "Quoted \\"value\\" with #hash"\n'
            "---\n# Body\n"
        )
        fm_m = graph_engine.parse_frontmatter(multi_doc)
        self.assertEqual(fm_m["description"], "First line of description second line here.")
        self.assertEqual(fm_m["notes"], "Alpha\nBeta")
        self.assertEqual(fm_m["summary"], 'Quoted "value" with #hash')

    def test_v190_raw_links_incoming_edge_healing_and_budget_edges_dirty(self):
        # 1. Source page references a not-yet-existing target via wikilink and markdown link
        src_p = self.write_page(
            "areas/projects/plan.md",
            "---\nsummary: Plan\ntags: [work]\n---\n# Plan\n\n"
            "Waiting for [[Future Partner]] and [Spec](spec-doc.md).\n",
        )
        graph_engine.sync_index(self.brain)
        g0 = graph_engine.inspect_page_graph(self.brain, "areas/projects/plan.md", include_unlinked=False)
        self.assertEqual(g0["outlinks"], [])

        # Touch/remember mtime of plan.md so plan.md is NOT reparsed from disk
        plan_mtime = os.stat(src_p).st_mtime

        # 2. Now create the targets — incoming edges from plan.md must heal purely from SQLite `raw_links`!
        self.write_page(
            "people/future-partner.md",
            "---\nsummary: Partner\ntags: [person]\n---\n# Future Partner\n",
        )
        self.write_page(
            "areas/projects/spec-doc.md",
            "---\nsummary: Spec\ntags: [work]\n---\n# Spec Doc\n",
        )
        # Budget=0 simulates time-budget cut before finishing -> marks `edges_dirty='1'`
        graph_engine.sync_index(self.brain, budget=0.0)
        conn = graph_engine.open_graph_db(self.brain)
        try:
            dirty_flag = conn.execute("SELECT val FROM meta WHERE key = 'edges_dirty'").fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(dirty_flag)
        self.assertEqual(dirty_flag["val"], "1")

        # Full sync clears `edges_dirty='0'` and heals incoming edges without touching plan.md
        graph_engine.sync_index(self.brain, budget=None)
        self.assertEqual(os.stat(src_p).st_mtime, plan_mtime)
        conn = graph_engine.open_graph_db(self.brain)
        try:
            dirty_after = conn.execute("SELECT val FROM meta WHERE key = 'edges_dirty'").fetchone()
        finally:
            conn.close()
        self.assertEqual(dirty_after["val"], "0")

        g_partner = graph_engine.inspect_page_graph(self.brain, "people/future-partner.md", include_unlinked=False)
        self.assertTrue(any(b["src"] == "areas/projects/plan.md" for b in g_partner["backlinks"]), g_partner)
        g_spec = graph_engine.inspect_page_graph(self.brain, "areas/projects/spec-doc.md", include_unlinked=False)
        self.assertTrue(any(b["src"] == "areas/projects/plan.md" for b in g_spec["backlinks"]), g_spec)

        # 3. Re-aliasing target heals unresolved wikilink pointing to the newly added alias
        self.write_page(
            "areas/projects/alias-ref.md",
            "---\nsummary: Ref\ntags: [work]\n---\n# Ref\n\nUses [[Secret Codename]].\n",
        )
        graph_engine.sync_index(self.brain)
        self.write_page(
            "people/future-partner.md",
            "---\nsummary: Partner\ntags: [person]\naliases: [Secret Codename]\n---\n# Future Partner\n",
        )
        graph_engine.sync_index(self.brain)
        g_partner2 = graph_engine.inspect_page_graph(self.brain, "people/future-partner.md", include_unlinked=False)
        self.assertTrue(any(b["src"] == "areas/projects/alias-ref.md" for b in g_partner2["backlinks"]), g_partner2)

    def test_v190_include_unlinked_false_and_percent20_space_filenames(self):
        self.write_page(
            "areas/notes/My Guide.md",
            "---\nsummary: Guide with spaces\ntags: [work]\naliases: [SpaceGuide]\n---\n# My Guide\n\nDetails.\n",
        )
        self.write_page(
            "areas/notes/ref.md",
            "---\nsummary: Reference\ntags: [work]\n---\n# Ref\n\nSee [[My Guide]] and plain mention SpaceGuide.\n",
        )
        self.write_page(
            "areas/notes/unlinked.md",
            "---\nsummary: Unlinked\ntags: [work]\n---\n# Unlinked\n\nMentions SpaceGuide without brackets.\n",
        )
        idx = graph_engine.sync_index(self.brain)

        # `include_unlinked=False` skips unlinked disk scan
        g_fast = graph_engine.inspect_page_graph(self.brain, "areas/notes/My Guide.md", include_unlinked=False)
        self.assertEqual(g_fast["unlinked_mentions"], [])
        g_full = graph_engine.inspect_page_graph(self.brain, "areas/notes/My Guide.md", include_unlinked=True)
        self.assertTrue(any(u["src"] == "areas/notes/unlinked.md" for u in g_full["unlinked_mentions"]), g_full)

        # Wikilink compilation encodes spaces as `%20`, and validation resolves `%20` with zero broken links
        rels = {
            "areas/notes/My Guide.md": os.path.join(self.brain, "areas/notes/My Guide.md"),
            "areas/notes/ref.md": os.path.join(self.brain, "areas/notes/ref.md"),
            "areas/notes/unlinked.md": os.path.join(self.brain, "areas/notes/unlinked.md"),
        }
        v1 = graph_engine.validate_and_analyze_brain(self.brain, os.path.dirname(self.brain), rels, idx=idx)
        self.assertEqual(v1["broken"], [])
        compiled, cnt = v1["wikilink_files"]["areas/notes/ref.md"]
        self.assertEqual(cnt, 1)
        self.assertIn("[My Guide](My%20Guide.md)", compiled)

        # Persist compiled `%20` link, re-sync, verify backlink + zero broken links
        self.write_page("areas/notes/ref.md", compiled)
        idx2 = graph_engine.sync_index(self.brain)
        v2 = graph_engine.validate_and_analyze_brain(self.brain, os.path.dirname(self.brain), rels, idx=idx2)
        self.assertEqual(v2["broken"], [], v2["broken"])
        g_after = graph_engine.inspect_page_graph(self.brain, "areas/notes/My Guide.md", include_unlinked=False)
        self.assertTrue(any(b["src"] == "areas/notes/ref.md" for b in g_after["backlinks"]), g_after)

    def test_v200_frontmatter_single_source_of_truth(self):
        from atlas_lib import frontmatter as fm_mod

        self.assertIs(graph_engine.parse_frontmatter, fm_mod.parse_frontmatter)
        self.assertIs(graph_engine.frontmatter_end_offset, fm_mod.frontmatter_end_offset)
        self.assertIs(graph_engine.normalize_frontmatter_tags, fm_mod.normalize_frontmatter_tags)

        # Unclosed frontmatter (end <= 0 guard) must return empty dict / 0 offset safely
        self.assertEqual(fm_mod.frontmatter_end_offset("---\nsummary: Unclosed\n# Heading\n"), 0)
        self.assertEqual(fm_mod.parse_frontmatter("---\nsummary: Unclosed\n# Heading\n"), {})
        self.assertEqual(fm_mod.frontmatter_end_offset("---\n---not-a-closing-fence\n"), 0)

        # `#` inside quotes, escaped quotes, multiline >-/|, inline & block lists
        doc = (
            "---\n"
            'summary: "Issue #42: \\"Quoted\\" #tag" # trailing comment\n'
            "alias_single: 'Keep #hash inside single quotes' # comment\n"
            "tags: [auto, 'kfz', \"#special\"]\n"
            "description: >-\n"
            "  Line one\n"
            "  line two\n"
            "notes: |\n"
            "  First\n"
            "  Second\n"
            "---\n# Body\n"
        )
        parsed = fm_mod.parse_frontmatter(doc)
        self.assertEqual(parsed["summary"], 'Issue #42: "Quoted" #tag')
        self.assertEqual(parsed["alias_single"], "Keep #hash inside single quotes")
        self.assertEqual(parsed["tags"], ["auto", "kfz", "#special"])
        self.assertEqual(parsed["description"], "Line one line two")
        self.assertEqual(parsed["notes"], "First\nSecond")

        # `yaml_quote_scalar` round-trips special YAML characters cleanly
        quoted = fm_mod.yaml_quote_scalar('Note: #99 "check"')
        self.assertEqual(fm_mod.parse_frontmatter(f"---\nsummary: {quoted}\n---\n")["summary"], 'Note: #99 "check"')

        # `normalize_frontmatter_tags` replaces synonym and deduplicates
        norm_doc, ch = fm_mod.normalize_frontmatter_tags(
            "---\ntags: [kfz, auto]\n---\n# Car\n",
            {"kfz": "auto"},
        )
        self.assertIn("tags: [auto]", norm_doc)
        self.assertEqual(ch, [("kfz", "auto")])

    def test_v200_rrf_4_signal_fusion_and_temporal_decay(self):
        today = dt.date.today()
        recent_day = (today - dt.timedelta(days=2)).isoformat()
        recent_yr = recent_day[:4]

        # Canonical well-linked page vs unlinked older page vs old journal log
        self.write_page(
            "areas/work/alpha-protocol.md",
            f"---\nsummary: AlphaProtocol Master Spec\ntags: [work]\nverified: {today.isoformat()}\n---\n"
            "# AlphaProtocol\n\nCore architecture and deployment steps for AlphaProtocol.\n",
        )
        self.write_page(
            "areas/work/alpha-draft.md",
            "---\nsummary: AlphaProtocol Draft Notes\ntags: [work]\nverified: 2021-01-10\n---\n"
            "# AlphaProtocol Draft\n\nOld rough notes about AlphaProtocol architecture.\n",
        )
        for i in range(4):
            self.write_page(
                f"areas/work/ref-{i}.md",
                f"---\nsummary: Ref {i}\ntags: [work]\n---\n# Ref {i}\n\n"
                "Uses [AlphaProtocol](alpha-protocol.md) in production.\n",
            )
        self.write_page(
            "journal/2023/2023-02-01.md",
            "---\nsummary: Daily log 2023-02-01\ntags: [log]\n---\n# 2023-02-01 · Log\n\n"
            "- 10:00 · Discussed AlphaProtocol and OldTokenZebra repeatedly (OldTokenZebra).\n",
        )
        self.write_page(
            f"journal/{recent_yr}/{recent_day}.md",
            f"---\nsummary: Daily log {recent_day}\ntags: [log]\n---\n# {recent_day} · Log\n\n"
            "- 10:00 · Checked OldTokenZebra once.\n",
        )
        self.write_page(
            "areas/finanzen/steuerbescheid.md",
            f"---\nsummary: Einkommensteuer\ntags: [finance]\nverified: {today.isoformat()}\n---\n"
            "# Steuer\n\nDer Einkommensteuerbescheid und Kundenrückgewinnung wurden geprüft.\n",
        )

        idx = graph_engine.sync_index(self.brain)

        # 1. Canonical high-backlink page beats unlinked old draft & old journal log via 4-signal RRF
        hits, _neigh = graph_engine.search_pages(self.brain, ["AlphaProtocol"], limit=6, idx=idx)
        rels = list(hits)
        self.assertGreaterEqual(len(rels), 2, hits)
        self.assertEqual(rels[0], "areas/work/alpha-protocol.md", hits)
        if "areas/work/alpha-draft.md" in rels:
            self.assertLess(rels.index("areas/work/alpha-protocol.md"), rels.index("areas/work/alpha-draft.md"), hits)
        if "journal/2023/2023-02-01.md" in rels:
            self.assertLess(rels.index("areas/work/alpha-protocol.md"), rels.index("journal/2023/2023-02-01.md"), hits)

        # 2. Temporal decay on daily journal logs: recent journal beats 3-year-old journal
        j_hits, _ = graph_engine.search_pages(self.brain, ["OldTokenZebra"], limit=5, idx=idx)
        j_rels = list(j_hits)
        self.assertEqual(j_rels[:2], [f"journal/{recent_yr}/{recent_day}.md", "journal/2023/2023-02-01.md"], j_hits)

        # 3. Compound German substring matches cleanly via FTS5 trigram + RRF fusion
        c_hits, _ = graph_engine.search_pages(self.brain, ["steuerbescheid"], limit=5, idx=idx)
        self.assertEqual(c_hits[0], "areas/finanzen/steuerbescheid.md", c_hits)

        # 4. `text_search=False` stays frontmatter-only
        nt_hits, _ = graph_engine.search_pages(self.brain, ["Kundenrückgewinnung"], limit=5, text_search=False, idx=idx)
        self.assertEqual(nt_hits, [], nt_hits)


if __name__ == "__main__":
    unittest.main()
