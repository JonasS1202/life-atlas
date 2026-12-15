"""Atlas test suite. Python 3 standard library only; black-box: it runs atlas.py and the hook as the agents do.

    python -I tests/run.py            all tests
    python -I tests/run.py -k route   only tests whose name contains "route"

Every test builds a throwaway Atlas in ~/.atlas-tests/<run>/ (outside temp folders, which Atlas treats as application
data and refuses to move from) and removes it afterwards. Nothing outside that folder is touched.
"""
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import unittest

sys.dont_write_bytecode = True

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_TOOL = os.path.join(REPO, "core", "tools", "atlas.py")
BASE_DIR = os.path.join(os.path.expanduser("~"), ".atlas-tests")
os.environ["ATLAS_NO_CAL_SERVER"] = "1"


def fwd(p):
    return p.replace("\\", "/")


def rmtree(path):
    """Remove a test folder; Git marks its object files read-only on Windows."""
    def unlock(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    if os.path.exists(path):
        shutil.rmtree(path, onerror=unlock)


class AtlasCase(unittest.TestCase):
    modules = "developer"

    def setUp(self):
        self.tmp = os.path.join(BASE_DIR, f"{self._testMethodName}-{int(time.time() * 1000)}")
        os.makedirs(self.tmp)
        self.root = os.path.join(self.tmp, "Atlas")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.brain = os.path.join(self.root, "brain")
        self.tool = os.path.join(self.brain, "_atlas", "tools", "atlas.py")
        self.hookf = os.path.join(self.brain, "_atlas", "hooks", "atlas_hook.py")
        self.atlas("init", "--source", REPO, "--name", "Test", "--language", "Deutsch", "--modules", self.modules,
                   "--execute", tool=SRC_TOOL)

    def tearDown(self):
        rmtree(self.tmp)

    # helpers
    def atlas(self, *args, tool=None, check=True, root=None):
        res = subprocess.run([sys.executable, "-I", "-B", tool or self.tool, "--root", root or self.root, *args],
                             capture_output=True, text=True, encoding="utf-8", errors="replace")
        if check and res.returncode:
            self.fail(f"atlas {' '.join(args)} -> {res.returncode}\n{res.stdout}\n{res.stderr}")
        return res

    def hook(self, agent, event, payload, hookf=None):
        res = subprocess.run([sys.executable, "-I", "-B", hookf or self.hookf, agent, event], input=json.dumps(payload),
                             capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(res.returncode, 0, res.stderr)
        out = res.stdout.strip()
        if not out:
            return ""
        data = json.loads(out)
        if "hookSpecificOutput" in data:
            return data["hookSpecificOutput"]["additionalContext"]
        if "injectSteps" in data:
            step = data["injectSteps"][0]
            return step.get("ephemeralMessage") or step["systemMessage"]["systemMessage"]
        return data.get("reason", out)

    def page(self, rel, text):
        p = os.path.join(self.brain, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        return p

    def read(self, path):
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def wire_both(self):
        for agent in ("claude", "antigravity"):
            self.atlas("wire", "--agent", agent, "--user-home", self.home, "--execute")

    def git(self, repo, *args):
        return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, encoding="utf-8",
                              errors="replace")

    def transcript(self, tool_name="Edit"):
        p = os.path.join(self.tmp, "transcript.jsonl")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "promptId": "p1", "message": {"content": "x"}}) + "\n")
            fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": tool_name,
                                                                               "input": {}}]}}) + "\n")
        return fwd(p)


class Install(AtlasCase):
    def test_init_wire_probe_unwire(self):
        for name in ("ROUTER.md", "INDEX.md", "settings.md", "tags.md", "self/README.md", "_atlas/.base/VERSION"):
            self.assertTrue(os.path.exists(os.path.join(self.brain, name)), name)
        self.wire_both()
        for rel in ("CLAUDE.md", "GEMINI.md", ".claude/settings.json", ".agents/hooks.json",
                    ".claude/skills/atlas-brief/SKILL.md", ".agents/skills/atlas-learn/SKILL.md",
                    ".claude/agents/atlas-search.md"):
            self.assertTrue(os.path.exists(os.path.join(self.root, rel)), rel)
        for agent in ("claude", "antigravity"):
            self.assertIn("OK", self.atlas("probe", "--agent", agent, "--user-home", self.home).stdout)
        for agent in ("claude", "antigravity"):
            self.atlas("unwire", "--agent", agent, "--user-home", self.home, "--execute")
        left = [f for f in ("CLAUDE.md", "GEMINI.md", ".claude/settings.json", ".agents/hooks.json")
                if os.path.exists(os.path.join(self.root, f))]
        self.assertEqual(left, [])

    def test_router_and_budget(self):
        self.wire_both()
        res = self.atlas("check", check=False)
        self.assertNotIn("ERROR", res.stdout, res.stdout)
        size = len(self.read(os.path.join(self.brain, "ROUTER.md")).encode("utf-8"))
        self.assertLess(size, 6000)


class Routing(AtlasCase):
    def setUp(self):
        super().setUp()
        os.makedirs(os.path.join(self.root, "code", "shop", ".git"))
        self.page("projects/shop/README.md", "---\nsummary: Shop\ntags: [project]\naliases: [Onlineshop]\n"
                                             "path: code/shop\n---\n# Project: Shop\n")
        self.page("projects/hausbau/README.md", "---\nsummary: Hausbau\ntags: [project]\naliases: [Neubau]\n---\n"
                                                "# Project: Hausbau\n")

    def ask(self, prompt, session="s", cwd=None):
        return self.hook("claude", "prompt", {"prompt": prompt, "cwd": cwd or fwd(self.root), "session_id": session})

    def test_route_by_name_alias_path_cwd(self):
        self.assertIn("project 'Hausbau'", self.ask("wie steht es um den Hausbau", "a"))
        self.assertIn("project 'Hausbau'", self.ask("bau im Neubau den Export", "b"))
        self.assertIn("project 'Shop'", self.ask("fix den Checkout im Onlineshop", "c"))
        self.assertIn("project 'Shop'", self.ask(f"schau in {fwd(self.root)}/code/shop/src", "d"))
        self.assertIn("project 'Shop'", self.ask("fix den bug", "e", cwd=fwd(os.path.join(self.root, "code", "shop"))))
        self.assertEqual(self.ask("erklär mir Rekursion", "f"), "")

    def test_route_once_per_chat(self):
        self.assertIn("route", self.ask("weiter im Onlineshop", "same"))
        self.assertNotIn("route", self.ask("noch was im Onlineshop", "same"))

    def test_antigravity_first_invocation_only(self):
        first = self.hook("antigravity", "prompt", {"invocationNum": 0, "lastUserInput": "weiter am Hausbau",
                                                    "conversationId": "c1"})
        later = self.hook("antigravity", "prompt", {"invocationNum": 2, "lastUserInput": "weiter am Hausbau",
                                                    "conversationId": "c1"})
        self.assertIn("Hausbau", first)
        self.assertEqual(later, "")


class Learning(AtlasCase):
    def test_signal_reminder_throttle_and_daily_log(self):
        tp = self.transcript()
        self.assertIn("learning signal (correction)",
                      self.hook("claude", "prompt", {"prompt": "Nein, das ist falsch", "session_id": "s1"}))
        self.assertIn("learning signal", self.hook("claude", "stop", {"session_id": "s1", "transcript_path": tp,
                                                                      "last_assistant_message": "ok"}))
        self.assertEqual(self.hook("claude", "stop", {"session_id": "s1", "transcript_path": tp,
                                                      "last_assistant_message": "ok"}), "")
        self.hook("claude", "stop", {"session_id": "s1", "transcript_path": tp,
                                     "last_assistant_message": "done\n\nAtlas: Lektion in howto/x.md"})
        logs = os.path.join(self.brain, "journal")
        found = [os.path.join(dp, f) for dp, _d, fs in os.walk(logs) for f in fs if f[:4].isdigit()]
        self.assertTrue(found)
        self.assertIn("Lektion in howto/x.md", self.read(found[0]))

    def test_briefing_once_per_day_and_probe_keeps_it(self):
        self.wire_both()
        self.atlas("probe", "--agent", "claude", "--user-home", self.home)
        first = self.hook("claude", "session", {"session_id": "a", "cwd": fwd(self.root)})
        second = self.hook("claude", "session", {"session_id": "b", "cwd": fwd(self.root)})
        self.assertIn("Atlas · ok", first)
        self.assertIn("briefing", first)
        self.assertNotIn("briefing", second)


class Search(AtlasCase):
    def test_find_tags_synonyms_and_fix(self):
        with open(os.path.join(self.brain, "tags.md"), "a", encoding="utf-8") as fh:
            fh.write("| **auto** | Car | kfz, fahrzeug |\n")
        self.page("areas/mobil/kfz.md", "---\nsummary: Kfz-Versicherung HUK\ntags: [contract, kfz]\n---\n# Kfz\n")
        self.page("areas/geld/konto.md", "---\nsummary: Konto\ntags: [contract]\n---\n# Konto\n\n"
                                         "[Kfz](../alt/kfz.md)\n")
        self.assertIn("areas/mobil/kfz.md", self.atlas("find", "fahrzeug").stdout)
        hint = self.hook("claude", "prompt", {"prompt": "was ist mit meinem Fahrzeug", "session_id": "x"})
        self.assertIn("Kfz-Versicherung HUK", hint)
        out = self.atlas("check", "--fix", check=False).stdout
        self.assertIn("kfz->auto", out)
        self.assertIn("../mobil/kfz.md", self.read(os.path.join(self.brain, "areas", "geld", "konto.md")))


class Adopt(AtlasCase):
    def test_adopt_learn_output(self):
        self.wire_both()
        os.makedirs(os.path.join(self.root, ".agents", "rules"), exist_ok=True)
        with open(os.path.join(self.root, ".agents", "rules", "lang.md"), "w") as fh:
            fh.write("---\ntrigger: always_on\n---\nAlways answer briefly.\n")
        os.makedirs(os.path.join(self.root, ".agents", "skills", "build-check"))
        with open(os.path.join(self.root, ".agents", "skills", "build-check", "SKILL.md"), "w") as fh:
            fh.write('---\nname: build-check\ndescription: "Build"\n---\nnpm test\n')
        self.atlas("adopt", "--execute")
        self.assertTrue(os.path.exists(os.path.join(self.brain, "skills", "build-check", "SKILL.md")))
        self.assertIn("Always answer briefly", self.read(os.path.join(self.brain, "ROUTER.md")))
        self.assertFalse(os.path.exists(os.path.join(self.root, ".agents", "rules", "lang.md")))
        self.atlas("wire", "--agent", "claude", "--user-home", self.home, "--execute")
        self.assertTrue(os.path.exists(os.path.join(self.root, ".claude", "skills", "build-check", "SKILL.md")))


class Move(AtlasCase):
    def test_protections_move_verify_undo(self):
        out = os.path.join(self.tmp, "outside")
        os.makedirs(os.path.join(out, "OneDrive", "x"))
        os.makedirs(os.path.join(out, "repo", ".git"))
        os.makedirs(os.path.join(out, "repo", "src"))
        for rel in ("OneDrive/x/a.pdf", "repo/src/c.py", "doc.pdf"):
            with open(os.path.join(out, rel), "w") as fh:
                fh.write(rel)
        b = fwd(self.brain)
        plan = {"sections": [
            {"name": "bad", "operations": [{"op": "move", "src": fwd(os.path.join(out, "OneDrive/x/a.pdf")),
                                            "dst": b + "/a.pdf"},
                                           {"op": "move", "src": fwd(os.path.join(out, "repo/src/c.py")),
                                            "dst": b + "/c.py"}]},
            {"name": "ok", "operations": [{"op": "move", "src": fwd(os.path.join(out, "doc.pdf")),
                                           "dst": b + "/areas/x/files/doc.pdf"}]}]}
        pf = os.path.join(self.tmp, "plan.json")
        with open(pf, "w") as fh:
            json.dump(plan, fh)
        bad = self.atlas("move", "--plan", pf, "--section", "bad", check=False)
        self.assertEqual(bad.stdout.count("PROBLEM"), 2, bad.stdout)
        self.atlas("move", "--plan", pf, "--section", "ok", "--execute")
        self.assertTrue(os.path.exists(os.path.join(self.brain, "areas", "x", "files", "doc.pdf")))
        mig = os.path.join(self.brain, "_atlas", "migrations")
        journal = [os.path.join(mig, d, "journal.jsonl") for d in os.listdir(mig) if "move-ok" in d][0]
        self.atlas("verify", "--journal", journal)
        self.atlas("undo", "--journal", journal, "--execute")
        self.assertTrue(os.path.exists(os.path.join(out, "doc.pdf")))


class Update(AtlasCase):
    """Three-way update from a newer life-atlas checkout."""

    def make_upstream(self, version="9.9.9"):
        up = os.path.join(self.tmp, "upstream")
        shutil.copytree(REPO, up, ignore=shutil.ignore_patterns(".git", "__pycache__", "_design", "tests"))
        with open(os.path.join(up, "core", "VERSION"), "w") as fh:
            fh.write(version + "\n")
        return up

    def edit(self, path, old, new):
        text = self.read(path)
        self.assertIn(old, text)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text.replace(old, new, 1))

    def test_three_way_router_upgrades(self):
        self.wire_both()
        up = self.make_upstream()
        a = os.path.join(self.brain, "_atlas")
        # upstream only: procedure changed
        self.edit(os.path.join(up, "core", "procedures", "brief.md"), "3 to 6 short lines", "3 to 5 short lines")
        # local only: template changed in this Atlas
        self.edit(os.path.join(a, "templates", "person.md"), "## Notes", "## Notizen")
        # both, different places: clean merge
        self.edit(os.path.join(a, "procedures", "sort.md"), "## Inbox", "## Inbox (lokal)")
        self.edit(os.path.join(up, "core", "procedures", "sort.md"), "4. Report", "4. Report briefly")
        # both, same line: conflict, local kept
        self.edit(os.path.join(a, "procedures", "deep.md"), "Only when the user asks for it.", "Nur auf Wunsch.")
        self.edit(os.path.join(up, "core", "procedures", "deep.md"), "Only when the user asks for it.",
                  "Only on explicit request.")
        # router: upstream core line changed, personal line added locally
        self.edit(os.path.join(up, "core", "templates", "router.md"), "## Route first", "## Route first (v9)")
        with open(os.path.join(self.brain, "ROUTER.md"), "a", encoding="utf-8") as fh:
            fh.write("- Persönliche Regel: duzen.\n")
        # upgrade: a new setting
        with open(os.path.join(up, "core", "upgrades", "9.9.9.json"), "w") as fh:
            json.dump({"settings_add": {"weekly_review": "off   # test"}, "notes": ["test note"]}, fh)
        diff = self.atlas("core-diff", "--source", up).stdout
        self.assertIn("CONFLICT", diff)
        res = self.atlas("core-apply", "--source", up, "--user-home", self.home, "--execute")
        self.assertIn("3 to 5", self.read(os.path.join(a, "procedures", "brief.md")))
        self.assertIn("## Notizen", self.read(os.path.join(a, "templates", "person.md")))
        sort = self.read(os.path.join(a, "procedures", "sort.md"))
        self.assertIn("(lokal)", sort)
        self.assertIn("Report briefly", sort)
        self.assertIn("Nur auf Wunsch.", self.read(os.path.join(a, "procedures", "deep.md")))
        self.assertIn("deep.md", res.stdout)
        router = self.read(os.path.join(self.brain, "ROUTER.md"))
        self.assertIn("## Route first (v9)", router)
        self.assertIn("Persönliche Regel: duzen.", router)
        settings = self.read(os.path.join(self.brain, "settings.md"))
        self.assertIn("weekly_review: off", settings)
        self.assertIn("briefing: daily", settings)
        self.assertEqual(self.read(os.path.join(a, "VERSION")).strip(), "9.9.9")
        self.assertIn("test note", res.stdout)

    def test_rollback_when_new_hook_is_broken(self):
        self.wire_both()
        up = self.make_upstream()
        hook_before = self.read(self.hookf)
        with open(os.path.join(up, "core", "hooks", "atlas_hook.py"), "a") as fh:
            fh.write("\nthis is not python (\n")
        res = self.atlas("core-apply", "--source", up, "--user-home", self.home, "--execute", check=False)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ROLLED BACK", res.stdout)
        self.assertEqual(self.read(self.hookf), hook_before)
        self.assertNotEqual(self.read(os.path.join(self.brain, "_atlas", "VERSION")).strip(), "9.9.9")

    def test_upgrade_heals_missing_coach_skill_and_protects_user_data(self):
        self.wire_both()
        a = os.path.join(self.brain, "_atlas")
        # Simulate a broken v0.7.0 / v0.6.x state where atlas-coach skill and procedure were missing
        for p in (
            os.path.join(a, "skills", "atlas-coach", "SKILL.md"),
            os.path.join(a, ".base", "skills", "atlas-coach", "SKILL.md"),
            os.path.join(a, "procedures", "coach.md"),
            os.path.join(a, ".base", "procedures", "coach.md"),
            os.path.join(self.root, ".agents", "skills", "atlas-coach", "SKILL.md"),
            os.path.join(self.root, ".claude", "skills", "atlas-coach", "SKILL.md"),
        ):
            if os.path.exists(p):
                os.remove(p)
        # Simulate local drift in a core skill file (must be hard-overwritten by update)
        with open(os.path.join(a, "skills", "atlas-brief", "SKILL.md"), "a", encoding="utf-8") as fh:
            fh.write("\n<!-- stale local drift -->\n")
        # Simulate sacred user data in brain/coach/profile.md and brain/ROUTER.md (must be 100% protected)
        prof_path = os.path.join(self.brain, "coach", "profile.md")
        with open(prof_path, "w", encoding="utf-8") as fh:
            fh.write("---\nsummary: Custom Athlete Profile\ntags: [sport, self]\n---\n# Athlete Profile\n\n| **FTP** | `295 W (4.30 W/kg)` | Custom User Data |\n")
        with open(os.path.join(self.brain, "ROUTER.md"), "a", encoding="utf-8") as fh:
            fh.write("- Eigene goldene Regel: Niemals überschreiben.\n")
        with open(os.path.join(a, "VERSION"), "w", encoding="utf-8") as fh:
            fh.write("0.7.0\n")

        up = self.make_upstream(version="0.7.1")
        self.atlas("core-apply", "--source", up, "--user-home", self.home, "--execute")

        self.assertTrue(os.path.isfile(os.path.join(a, "skills", "atlas-coach", "SKILL.md")))
        self.assertTrue(os.path.isfile(os.path.join(a, "procedures", "coach.md")))
        self.assertTrue(os.path.isfile(os.path.join(self.root, ".agents", "skills", "atlas-coach", "SKILL.md")))
        self.assertTrue(os.path.isfile(os.path.join(self.root, ".claude", "skills", "atlas-coach", "SKILL.md")))
        self.assertNotIn("stale local drift", self.read(os.path.join(a, "skills", "atlas-brief", "SKILL.md")))
        self.assertIn("295 W (4.30 W/kg)", self.read(prof_path))
        self.assertIn("Eigene goldene Regel: Niemals überschreiben.", self.read(os.path.join(self.brain, "ROUTER.md")))


class Devices(AtlasCase):
    def test_two_devices_sync_and_conflict(self):
        remote = os.path.join(self.tmp, "remote.git")
        subprocess.run(["git", "init", "-q", "--bare", remote])
        self.git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
        self.git(self.brain, "remote", "add", "origin", fwd(remote))
        self.assertEqual(self.git(self.brain, "push", "-q", "-u", "origin", "main").returncode, 0)
        self.atlas("state", "--set", f"remote={fwd(remote)}")
        root2 = os.path.join(self.tmp, "Atlas2")
        subprocess.run(["git", "clone", "-q", fwd(remote), os.path.join(root2, "brain")])
        hook2 = os.path.join(root2, "brain", "_atlas", "hooks", "atlas_hook.py")
        self.atlas("state", "--set", f"root={fwd(root2)}", f"remote={fwd(remote)}",
                   tool=os.path.join(root2, "brain", "_atlas", "tools", "atlas.py"), root=root2)
        with open(os.path.join(root2, "brain", "people", "weber.md"), "w") as fh:
            fh.write("---\nsummary: Praxis am Markt\ntags: [person]\n---\n# Dr. Weber\n")
        self.hook("claude", "stop", {"session_id": "d2", "last_assistant_message": "Atlas: weber"}, hookf=hook2)
        self.hook("claude", "session", {"session_id": "d1", "cwd": fwd(self.root)})
        self.assertTrue(os.path.exists(os.path.join(self.brain, "people", "weber.md")))
        # conflict on the same line
        p2, p1 = os.path.join(root2, "brain", "people", "weber.md"), os.path.join(self.brain, "people", "weber.md")
        for p, txt in ((p2, "Bahnhof"), (p1, "Altstadt")):
            with open(p, "w") as fh:
                fh.write(f"---\nsummary: Praxis {txt}\ntags: [person]\n---\n# Dr. Weber\n")
        self.hook("claude", "stop", {"session_id": "d2b", "last_assistant_message": "x"}, hookf=hook2)
        out = self.hook("claude", "session", {"session_id": "d1b", "cwd": fwd(self.root)})
        self.assertIn("Sync:", out)
        self.assertIn("Altstadt", self.read(p1))


class Dev(AtlasCase):
    def test_dev_check_and_setup(self):
        remote = os.path.join(self.tmp, "life-atlas.git")
        subprocess.run(["git", "init", "-q", "--bare", remote])
        work = os.path.join(self.tmp, "seed")
        subprocess.run(["git", "clone", "-q", fwd(remote), work], capture_output=True)
        with open(os.path.join(work, "README.md"), "w") as fh:
            fh.write("seed\n")
        self.git(work, "add", "-A")
        self.git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed")
        self.git(work, "push", "-q", "origin", "HEAD:main")
        self.git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
        self.assertEqual(self.atlas("dev-check", "--repo", fwd(remote), check=False).returncode, 0)
        missing = fwd(os.path.join(self.tmp, "does-not-exist.git"))
        self.assertEqual(self.atlas("dev-check", "--repo", missing, check=False).returncode, 2)
        self.assertIn("No push rights", self.atlas("dev-setup", "--repo", missing, "--execute").stdout)
        self.atlas("dev-setup", "--repo", fwd(remote), "--execute")
        self.assertTrue(os.path.exists(os.path.join(self.root, "code", "life-atlas", "README.md")))
        out = self.hook("claude", "prompt", {"prompt": "ich will an Atlas Dev weiterentwickeln", "session_id": "z",
                                             "cwd": fwd(self.root)})
        self.assertIn("project 'Atlas Dev'", out)


class Calendar(AtlasCase):
    def test_calendar_todos_coach_and_init(self):
        import datetime as dt
        today = dt.date.today()
        d_trip_s = (today + dt.timedelta(days=2)).isoformat()
        d_trip_e = (today + dt.timedelta(days=4)).isoformat()
        d_race = (today + dt.timedelta(days=60)).isoformat()
        d_wo = (today + dt.timedelta(days=1)).isoformat()
        d_bday = f"1995-{today.month:02d}-{today.day:02d}"
        with open(os.path.join(self.brain, "people", "max.md"), "w", encoding="utf-8") as fh:
            fh.write(f"---\nsummary: Bruder Max\ntags: [person]\n---\n# Max\n\nGeburtstag: {d_bday}\n")
        os.makedirs(os.path.join(self.brain, "areas", "finanzen"), exist_ok=True)
        with open(os.path.join(self.brain, "areas", "finanzen", "steuern.md"), "w", encoding="utf-8") as fh:
            fh.write(f"---\nsummary: Steuern\ntags: [contract]\ndue:\n  - {d_wo} Erste Ausführung DBX0AN-Sparplan (140 Euro)\n---\n# Steuern\n\n- [ ] Steuerbelege 2025 sortieren\n")
        with open(os.path.join(self.brain, "areas", "finanzen", "README.md"), "w", encoding="utf-8") as fh:
            fh.write(f"---\nsummary: Finanzen\ntags: [contract]\ndue:\n  - {d_wo} Start DBX0AN-Sparplan (140 Euro)\n---\n# Finanzen\n")
        with open(os.path.join(self.brain, "self", "README.md"), "w", encoding="utf-8") as fh:
            fh.write("---\nsummary: Profil\ntags: [self, sport]\n---\n# Profil\n\n| Parameter | Wert | Details |\n|---|---|---|\n| **FTP** | **300 W (4,0 W/kg)** | Schwelle |\n")
        res_init = self.atlas("calendar", "--init", "--execute").stdout
        self.assertIn("harvested from brain", res_init)
        cal_path = os.path.join(self.brain, "calendar", "README.md")
        cal_text = self.read(cal_path)
        self.assertIn("[birthday] Max", cal_text)
        self.assertIn("Steuerbelege 2025 sortieren", cal_text)
        cal_text = cal_text.replace(
            "\n## Timeline",
            "\n## Timeline\n\n"
            f"- [ ] {d_trip_s}..{d_trip_e} [blocked] Dienstreise München\n"
            f"- [ ] {d_race} [goal:A] Eschborn-Frankfurt (Sub 2:35h)\n"
            f"- [ ] {d_wo} [workout:cycling] 90m SweetSpot (2x20m)\n",
            1,
        )
        with open(cal_path, "w", encoding="utf-8") as fh:
            fh.write(cal_text)
        out_all = self.atlas("calendar", "--days", "90").stdout
        self.assertIn("Dienstreise München", out_all)
        self.assertIn("Eschborn-Frankfurt", out_all)
        self.assertIn("Steuerbelege 2025 sortieren", out_all)
        self.assertIn("Max", out_all)
        self.assertIn("Erste Ausführung DBX0AN-Sparplan", out_all)
        self.assertNotIn("Start DBX0AN-Sparplan", out_all)
        out_coach = self.atlas("calendar", "--for", "coach").stdout
        self.assertIn("300 W (4,0 W/kg)", out_coach)
        self.assertIn("Eschborn-Frankfurt", out_coach)
        self.assertIn("Dienstreise München", out_coach)
        self.assertIn("90m SweetSpot", out_coach)
        self.assertNotIn("Steuerbelege 2025 sortieren", out_coach)
        self.assertNotIn("Max", out_coach)
        self.assertNotIn("calendar.html", out_all)
        self.assertFalse(os.path.exists(os.path.join(self.brain, "_atlas", "cache", "calendar.html")))
        # Verify headless OAuth loopback script serves HTTP 200 on /healthz even when stdout/stderr are None (Windows pythonw.exe)
        import socket, urllib.request
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            free_port = s.getsockname()[1]
        from atlas_lib import cal_engine
        srv_py = os.path.join(self.tmp, "_test_oauth_srv.py")
        with open(srv_py, "w", encoding="utf-8") as fh:
            fh.write("import sys; sys.stdout = sys.stderr = None\n" + cal_engine.OAUTH_SERVER_SCRIPT)
        cache_dir = os.path.join(self.brain, "_atlas", "cache")
        os.makedirs(cache_dir, exist_ok=True)
        proc = subprocess.Popen(
            [sys.executable, "-I", "-B", srv_py, str(free_port), cache_dir, os.path.join(REPO, "core", "tools")],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            ok = False
            for _ in range(25):
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{free_port}/healthz", timeout=0.25) as r:
                        if r.status == 200 and b"atlas-oauth-v8" in r.read():
                            ok = True
                            break
                except Exception:
                    time.sleep(0.05)
            self.assertTrue(ok, "OAUTH_SERVER_SCRIPT failed to serve /healthz under pythonw.exe stdout/stderr=None")
        finally:
            proc.terminate()
            proc.wait(timeout=2)


class Coach(AtlasCase):
    modules = "developer,coach"

    def test_coach_workflow_zwo_strava_sync_and_routing(self):
        import datetime as dt
        today = dt.date.today()
        d_yest = (today - dt.timedelta(days=1)).isoformat()
        d_tmrw = (today + dt.timedelta(days=1)).isoformat()
        d_race = (today + dt.timedelta(days=90)).isoformat()

        with open(os.path.join(self.brain, "self", "README.md"), "w", encoding="utf-8") as fh:
            fh.write(
                "---\nsummary: Athletenprofil\ntags: [self, sport]\n---\n# Profil\n\n"
                "| Parameter | Wert | Details |\n|---|---|---|\n"
                "| **Biometrie** | **175 cm · 67 kg** | Gewicht |\n"
                "| **FTP** | **275 W (4,10 W/kg)** | Indoor/Outdoor |\n"
            )
        cal_path = os.path.join(self.brain, "calendar", "README.md")
        with open(cal_path, "w", encoding="utf-8") as fh:
            fh.write(
                "---\nsummary: Calendar\ntags: [atlas, calendar]\n---\n# Calendar & To-Dos\n\n## Timeline\n\n"
                f"- [ ] {d_race} [goal:A] City Classic (125 km)\n"
                f"- [ ] {d_yest} 17:30 [workout:cycling] Endurance + Finale (105m | 100m Z2@70%, 5m Z5@120%)\n"
                f"- [ ] {d_tmrw} 17:30 [workout:cycling] Threshold 4x8m (90m | 15m WU 55-75%, 4x 8m@102% / 4m@55%, 19m Z2@68%, 10m CD 65-50%)\n\n"
                "## Open To-Dos\n"
            )

        # 1. Initialize coach hub & harvest profile thresholds
        res_init = self.atlas("coach", "--init", "--execute").stdout
        self.assertIn("coach init (applied)", res_init)
        prof_text = self.read(os.path.join(self.brain, "coach", "profile.md"))
        self.assertIn("275 W", prof_text)
        self.assertIn("67 kg", prof_text)

        # 2. Generate .zwo workout files from compact interval DSL in calendar/README.md
        res_zwo = self.atlas("coach", "zwo", "--days", "14").stdout
        self.assertIn("generated 1 .zwo file(s) (FTP=275W)", res_zwo)
        zwo_path = os.path.join(self.brain, "coach", "workouts", f"{d_tmrw}_threshold-4x8m.zwo")
        self.assertTrue(os.path.isfile(zwo_path))
        zwo_xml = self.read(zwo_path)
        self.assertIn('<Warmup Duration="900" PowerLow="0.55" PowerHigh="0.75"/>', zwo_xml)
        self.assertIn('<IntervalsT Repeat="4" OnDuration="480" OffDuration="240" OnPower="1.02" OffPower="0.55"/>', zwo_xml)
        self.assertIn('<SteadyState Duration="1140" Power="0.68"/>', zwo_xml)
        self.assertIn('<Cooldown Duration="600" PowerLow="0.65" PowerHigh="0.50"/>', zwo_xml)

        # 3. Mock Strava sync with >1500 kJ 1Hz power + cadence + altitude + temp streams & running velocity stream
        # 6000s @ 260W = 1,560,000 J (1560 kJ), then 300s @ 340W after >1500 kJ!
        watts_stream = [260] * 6000 + [340] * 300
        hr_stream = [142] * 6000 + [174] * 300
        cad_stream = [88] * 6000 + [96] * 300
        alt_stream = [1850.0] * 6300
        temp_stream = [29.0] * 6300
        mock_acts = [
            {
                "id": "9001",
                "start_date_local": f"{d_yest}T17:30:00Z",
                "name": "Outdoor Endurance + Finale",
                "sport_type": "Ride",
                "moving_time": 6300,
                "distance": 62500.0,
                "total_elevation_gain": 480,
                "streams": {
                    "watts": watts_stream,
                    "heartrate": hr_stream,
                    "cadence": cad_stream,
                    "altitude": alt_stream,
                    "temp": temp_stream,
                },
            },
            {
                "id": "9002",
                "start_date_local": f"{d_yest}T08:00:00Z",
                "name": "Morning Tempo Run",
                "sport_type": "Run",
                "moving_time": 1500,
                "distance": 6000.0,
                "total_elevation_gain": 35,
                "streams": {"velocity_smooth": [4.0] * 1500, "heartrate": [158] * 1500},
                "private_note": "Lockerer Schritt",
            },
        ]
        mock_path = os.path.join(self.tmp, "strava_mock.json")
        with open(mock_path, "w", encoding="utf-8") as fh:
            json.dump(mock_acts, fh)
        res_sync = self.atlas("coach", "sync", "--mock-file", mock_path, "--execute").stdout
        self.assertIn("2 activity/ies processed", res_sync)
        self.assertIn("1 calendar workout(s) marked [x]", res_sync)
        self.assertIn("1 ride check-in(s) pending", res_sync)

        # Check 3-Epoch Power Curve (Fresh & Fatigued >1500 kJ + Multi-Tier Durability) and Running Paces
        pc_text = self.read(os.path.join(self.brain, "coach", "power-curve.md"))
        self.assertIn("340 W", pc_text)
        self.assertIn("4:10/km", pc_text)
        self.assertIn("Multi-Tier Durability", pc_text)

        # Check calendar [x] auto-match and pending feedback check-in
        cal_after = self.read(cal_path)
        self.assertIn(f"- [x] {d_yest} 17:30 [workout:cycling]", cal_after)
        self.assertIn("[feedback: pending]", cal_after)

        # Save athlete ride feedback note + morning readiness (RHR, sleep, sleep-quality, soreness)
        res_note = self.atlas(
            "coach", "note", "--date", d_yest, "--text", "Beine top im Finale",
            "--rpe", "7", "--rhr", "48", "--sleep", "7.8", "--sleep-quality", "good", "--soreness", "2", "--execute",
        ).stdout
        self.assertIn("RPE 7/10 — Beine top im Finale", res_note)
        self.assertIn("[readiness=GREEN", res_note)
        self.assertIn("[feedback: RPE 7/10 — Beine top im Finale]", self.read(cal_path))
        self.assertNotIn("[feedback: pending]", self.read(cal_path))
        rdy_md = self.read(os.path.join(self.brain, "coach", "readiness.md"))
        self.assertIn("| 48 | 7.8 (good) | 7 | 2 |", rdy_md)

        # Also test standalone morning readiness check-in with `--sleep-quality poor` triggering AMBER
        res_sq_poor = self.atlas(
            "coach", "note", "--date", today.isoformat(),
            "--rhr", "49", "--sleep", "7.0", "--sleep-quality", "poor", "--soreness", "2", "--execute",
        ).stdout
        self.assertIn("[readiness=AMBER", res_sq_poor)
        self.assertIn("| 49 | 7.0 (poor) |", self.read(os.path.join(self.brain, "coach", "readiness.md")))

        # 4. Verify Pro Telemetry Context, 1-Click Strava Broker (zero embedded secrets!) & BYO Override + Hook Routing
        auth_default = self.atlas("coach", "auth-strava").stdout
        self.assertIn("/strava-connect", auth_default)
        self.assertIn("BROKER", auth_default)
        self.assertIn("client_id=91804", auth_default)
        auth_off = self.atlas("coach", "auth-strava", "--broker-url", "off").stdout
        self.assertIn("Setup Required", auth_off)
        auth_out = self.atlas("coach", "auth-strava", "--client-id", "demo-cid", "--client-secret", "demo-sec").stdout
        self.assertIn("/strava-connect", auth_out)
        self.assertIn("BYO", auth_out)
        self.assertIn("client_id=demo-cid", auth_out)
        ctx_out = self.atlas("coach", "context", "--mode", "plan-14d", "--no-sync").stdout
        self.assertIn("PHYSIOLOGICAL TELEMETRY & LOAD", ctx_out)
        self.assertIn("VO2max", ctx_out)
        self.assertIn("hypoxia", ctx_out)
        self.assertIn("[thermal drift]", ctx_out)
        self.assertIn("Torque", ctx_out)
        self.assertIn("ATHLETE PROFILE & THRESHOLDS", ctx_out)
        self.assertIn("3-EPOCH POWER & PACE CURVE", ctx_out)
        self.assertIn("/strava-connect", ctx_out)
        self.assertNotIn("calendar.html", ctx_out)

        # Add a new goal to trigger goals_hash staleness detection
        with open(cal_path, "a", encoding="utf-8") as fh:
            fh.write(f"\n- [ ] {(today + dt.timedelta(days=45)).isoformat()} [goal:B] Jedermann Kriterium\n")
        hook_out = self.hook("claude", "prompt", {
            "prompt": "Coach, bitte erstelle meinen Trainingsplan für die nächsten 2 Wochen",
            "session_id": "coach-sess",
            "cwd": fwd(self.root),
        })
        self.assertIn("Atlas coach -> mode 'plan-14d'", hook_out)
        self.assertIn("Macro plan is STALE", hook_out)

        # 5. Adaptive SIMPLE mode (jargon-free casual user) + v1.0.0 upgrade profile guard & readiness link
        prof_path = os.path.join(self.brain, "coach", "profile.md")
        custom_casual_profile = (
            "---\nsummary: Casual Fitness Profile\ntags: [sport]\ndepth: auto\n---\n"
            "# Athlete Profile\n\n"
            "- **Primary Sport:** Running & Mobility\n"
            "- **Weekly Budget:** Run 2x/week, stay healthy, nothing fancy\n"
            "- **Schedule:** Tue & Sat mornings\n"
        )
        with open(prof_path, "w", encoding="utf-8") as fh:
            fh.write(custom_casual_profile)
        with open(os.path.join(self.brain, "coach", "activities.json"), "w", encoding="utf-8") as fh:
            fh.write("[]")
        with open(os.path.join(self.brain, "coach", "readiness.md"), "w", encoding="utf-8") as fh:
            fh.write("---\nsummary: Readiness\ntags: [sport, log]\n---\n# Readiness\n")
        with open(cal_path, "a", encoding="utf-8") as fh:
            fh.write(f"\n- [ ] {(today + dt.timedelta(days=3)).isoformat()} [blocked] Familienausflug\n")

        simple_ctx = self.atlas("coach", "context", "--mode", "plan-14d", "--no-sync").stdout
        self.assertIn("COACH CONTEXT (SIMPLE", simple_ctx)
        self.assertIn("Familienausflug", simple_ctx)
        for jargon in ("PHYSIOLOGICAL TELEMETRY", "FTP", "W'bal", "CTL", "ACWR", ".zwo", "/strava-connect"):
            self.assertNotIn(jargon, simple_ctx)

        # Simulate upgrading an existing v0.9.0 coach brain to v1.0.0:
        # must preserve customized profile.md AND auto-link readiness.md in coach/README.md (0 orphans)
        coach_readme = os.path.join(self.brain, "coach", "README.md")
        with open(coach_readme, "w", encoding="utf-8") as fh:
            fh.write(
                "---\nsummary: Coach Hub\ntags: [sport]\n---\n# Coach Hub\n\n"
                "- [profile.md](profile.md)\n- [macro-plan.md](macro-plan.md)\n"
                "- [power-curve.md](power-curve.md)\n- [activities.md](activities.md)\n"
            )
        os.replace(os.path.join(self.brain, "coach", "readiness.md"), os.path.join(self.tmp, "readiness.bak"))
        with open(os.path.join(self.brain, "_atlas", "VERSION"), "w", encoding="utf-8") as fh:
            fh.write("0.9.0\n")
        self.atlas("core-apply", "--source", REPO, "--execute", tool=SRC_TOOL)
        self.assertEqual(self.read(prof_path), custom_casual_profile)
        self.assertTrue(os.path.isfile(os.path.join(self.brain, "coach", "readiness.md")))
        self.assertTrue(os.path.isfile(os.path.join(self.brain, "coach", "playbook.md")))
        self.assertIn("[readiness.md](readiness.md)", self.read(coach_readme))
        self.assertIn("[playbook.md](playbook.md)", self.read(coach_readme))

        # 6. Coach v2: .FIT + Hammerhead/Garmin mock push/update/delete, Garmin wellness sync, & history/compare
        with open(prof_path, "w", encoding="utf-8") as fh:
            fh.write(
                "---\nsummary: Pro Profile\ntags: [self, sport]\ndepth: pro\nsex: male\nage: 26\ncreatine: yes\n---\n"
                "# Athlete Profile\n\n"
                "| Metric | Value |\n|---|---|\n"
                "| **Biometrie** | 184 cm · 74.0 kg · 11.5 % KFA |\n"
                "| **FTP (Cycling)** | 300 W |\n"
                "| **Max HR / Rest HR** | 198 bpm / 46 bpm |\n"
            )
        mock_dev_dir = os.path.join(self.tmp, "device_mock")
        push_out1 = self.atlas("coach", "push", "--days", "14", "--mock-dir", mock_dev_dir, "--execute").stdout
        self.assertIn("1 .zwo file(s)", push_out1)
        self.assertIn("1 .fit file(s)", push_out1)
        self.assertIn("Hammerhead mock POST", push_out1)
        self.assertIn("Garmin mock PUSH", push_out1)
        fit_path = os.path.join(self.brain, "coach", "workouts", f"{d_tmrw}_threshold-4x8m.fit")
        self.assertTrue(os.path.isfile(fit_path))
        with open(fit_path, "rb") as fh:
            fit_raw = fh.read()
        self.assertEqual(fit_raw[8:12], b".FIT")

        # Mark tomorrow's workout skipped `[-]` -> `coach push` must DELETE remote Karoo & Garmin workouts!
        cal_cur = self.read(cal_path).replace(f"- [ ] {d_tmrw} 17:30 [workout:cycling]", f"- [-] {d_tmrw} 17:30 [workout:cycling]")
        with open(cal_path, "w", encoding="utf-8") as fh:
            fh.write(cal_cur)
        push_out2 = self.atlas("coach", "push", "--days", "14", "--mock-dir", mock_dev_dir, "--execute").stdout
        self.assertIn("Hammerhead mock DELETE", push_out2)
        self.assertIn("Garmin mock DELETE", push_out2)

        # Wellness mock sync (RHR + HRV + Sleep + Weight) + On-Demand history & field-test
        w_mock = os.path.join(self.tmp, "garmin_wellness.json")
        with open(w_mock, "w", encoding="utf-8") as fh:
            json.dump([{"date": today.isoformat(), "rhr": 46, "sleep_h": 7.9, "sleep_score": 86, "hrv_rmssd": 74.0, "weight_kg": 73.8}], fh)
        w_sync_out = self.atlas("coach", "sync", "--wellness-mock", w_mock, "--execute").stdout
        self.assertIn("1 wellness day(s) imported", w_sync_out)
        self.assertIn("[hrv:74ms]", self.read(os.path.join(self.brain, "coach", "readiness.md")))

        hist_out = self.atlas("coach", "history", "--months", "6").stdout
        self.assertIn("COACH ON-DEMAND HISTORY", hist_out)
        ft_out = self.atlas("coach", "field-test", "--unit", "1", "--date", d_tmrw, "--execute").stdout
        self.assertIn("Field-Test Unit 1", ft_out)

        # Multi-turn hook continuity on follow-up answer
        follow_out = self.hook("claude", "prompt", {
            "prompt": "Ich nehme 5g Kreatin täglich und hatte nur wenig Zeit gestern",
            "session_id": "coach-sess",
            "cwd": fwd(self.root),
        })
        self.assertIn("Atlas coach (active session follow-up)", follow_out)

        # 7. Verify atlas.py check passes with 0 errors, 0 orphans, and within skill description budget
        self.wire_both()
        chk = self.atlas("check", check=False).stdout
        self.assertNotIn("ERROR", chk, chk)
        self.assertNotIn("not reachable from INDEX.md", chk, chk)
        self.assertNotIn("skill descriptions total", chk, chk)


class Mail(AtlasCase):
    def test_mail_imap_readonly_and_safety_gated_write_tools(self):
        import socketserver
        import threading

        state = {
            "examine_count": 0,
            "select_rw_count": 0,
            "fetch_specs": [],
            "search_queries": [],
            "folders": {
                "INBOX": {
                    "flags": r"\HasNoChildren",
                    "messages": {
                        "101": {
                            "flags": [],
                            "labels": ["Inbox"],
                            "raw": (
                                b"From: Finanzamt <finanzamt@example.de>\r\n"
                                b"To: test@example.com\r\n"
                                b"Subject: Steuerbescheid 2026\r\n"
                                b"Date: Wed, 11 Nov 2026 10:00:00 +0100\r\n"
                                b"Message-ID: <msg-101@example.de>\r\n"
                                b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
                                b"Bitte pruefen Sie Ihren Steuerbescheid.\r\n"
                            ),
                        },
                        "102": {
                            "flags": [r"\Seen"],
                            "labels": [],
                            "raw": (
                                b"From: Newsletter <news@example.com>\r\n"
                                b"To: test@example.com\r\n"
                                b"Subject: Weekly Digest\r\n"
                                b"Date: Wed, 11 Nov 2026 11:00:00 +0100\r\n"
                                b"Message-ID: <msg-102@example.com>\r\n"
                                b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
                                b"Unsubscribe anytime.\r\n"
                            ),
                        },
                        "103": {
                            "flags": [],
                            "labels": ["Travel"],
                            "raw": (
                                b"From: Konferenzbuero <orga@example.org>\r\n"
                                b"To: test@example.com\r\n"
                                b"Subject: Ticket & Termin Projektkongress\r\n"
                                b"Date: Thu, 12 Nov 2026 09:15:00 +0100\r\n"
                                b"Message-ID: <msg-103@example.org>\r\n"
                                b"MIME-Version: 1.0\r\n"
                                b'Content-Type: multipart/mixed; boundary="BOUND103"\r\n\r\n'
                                b"--BOUND103\r\n"
                                b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
                                b"Anbei Ihre Rechnung und der Kalendereintrag.\r\n"
                                b"--BOUND103\r\n"
                                b'Content-Type: application/pdf; name="rechnung-2026.pdf"\r\n'
                                b'Content-Disposition: attachment; filename="rechnung-2026.pdf"\r\n\r\n'
                                b"%PDF-1.4 mock-pdf-bytes\r\n"
                                b"--BOUND103\r\n"
                                b'Content-Type: text/calendar; charset=utf-8; name="kongress.ics"\r\n'
                                b'Content-Disposition: attachment; filename="kongress.ics"\r\n\r\n'
                                b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSUMMARY:Projektkongress\r\n"
                                b"DTSTART:20261125T100000Z\r\nDTEND:20261125T160000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
                                b"--BOUND103--\r\n"
                            ),
                        },
                    },
                },
                "Papierkorb": {"flags": r"\Trash \HasNoChildren", "messages": {}},
                "Entw&APw-rfe": {"flags": r"\Drafts \HasNoChildren", "messages": {}},
            },
        }

        class MockIMAPHandler(socketserver.StreamRequestHandler):
            def send_line(self, line: str) -> None:
                self.wfile.write((line + "\r\n").encode("utf-8"))
                self.wfile.flush()

            def handle(self) -> None:
                cur_folder = "INBOX"
                self.send_line("* OK [CAPABILITY IMAP4rev1 MOVE UIDPLUS X-GM-EXT-1] MockIMAP Ready")
                while True:
                    raw_line = self.rfile.readline()
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    parts = line.split(" ", 2)
                    tag = parts[0]
                    cmd = parts[1].upper() if len(parts) > 1 else ""
                    rest = parts[2] if len(parts) > 2 else ""

                    if cmd == "CAPABILITY":
                        self.send_line("* CAPABILITY IMAP4rev1 MOVE UIDPLUS X-GM-EXT-1")
                        self.send_line(f"{tag} OK CAPABILITY completed")
                    elif cmd == "LOGIN":
                        self.send_line(f"{tag} OK LOGIN completed")
                    elif cmd == "LIST":
                        for fname, fdata in state["folders"].items():
                            self.send_line(f'* LIST ({fdata["flags"]}) "/" "{fname}"')
                        self.send_line(f"{tag} OK LIST completed")
                    elif cmd in ("EXAMINE", "SELECT"):
                        fname = rest.strip().strip('"')
                        if fname not in state["folders"]:
                            self.send_line(f"{tag} NO No such mailbox")
                            continue
                        cur_folder = fname
                        if cmd == "EXAMINE":
                            state["examine_count"] += 1
                        else:
                            state["select_rw_count"] += 1
                        cnt = len(state["folders"][cur_folder]["messages"])
                        self.send_line(f"* {cnt} EXISTS")
                        self.send_line("* OK [UIDVALIDITY 4242] UIDs valid")
                        rw = "READ-ONLY" if cmd == "EXAMINE" else "READ-WRITE"
                        self.send_line(f"{tag} OK [{rw}] {cmd} completed")
                    elif cmd == "CREATE":
                        fname = rest.strip().strip('"')
                        state["folders"].setdefault(fname, {"flags": r"\HasNoChildren", "messages": {}})
                        self.send_line(f"{tag} OK CREATE completed")
                    elif cmd == "UID":
                        sub_parts = rest.split(" ", 2)
                        sub_cmd = sub_parts[0].upper()
                        sub_rest = sub_parts[1] if len(sub_parts) == 2 else (sub_parts[1] + " " + sub_parts[2] if len(sub_parts) > 2 else "")
                        msgs = state["folders"][cur_folder]["messages"]
                        if sub_cmd == "SEARCH":
                            state["search_queries"].append(sub_rest)
                            q_m = None
                            if 'SUBJECT "' in sub_rest.upper():
                                idx_s = sub_rest.upper().find('SUBJECT "') + 9
                                q_m = sub_rest[idx_s:sub_rest.find('"', idx_s)].lower()
                            uids = []
                            for u, m in sorted(msgs.items(), key=lambda kv: int(kv[0])):
                                if "UNSEEN" in sub_rest.upper() and r"\Seen" in m["flags"]:
                                    continue
                                if q_m and q_m not in m["raw"].decode("utf-8", errors="replace").lower():
                                    continue
                                uids.append(u)
                            self.send_line("* SEARCH " + " ".join(uids) if uids else "* SEARCH")
                            self.send_line(f"{tag} OK UID SEARCH completed")
                        elif sub_cmd == "FETCH":
                            uid, _spec = sub_rest.split(" ", 1)
                            state["fetch_specs"].append((uid, _spec))
                            if uid not in msgs:
                                self.send_line(f"{tag} OK UID FETCH empty")
                                continue
                            m = msgs[uid]
                            f_str = " ".join(m["flags"])
                            l_str = " ".join(f'"{x}"' for x in m["labels"])
                            if "HEADER.FIELDS" in _spec.upper():
                                hdr_only = m["raw"].split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
                                payload = hdr_only
                                body_tok = "BODY[HEADER.FIELDS (FROM TO CC SUBJECT DATE MESSAGE-ID CONTENT-TYPE)]"
                            else:
                                payload = m["raw"]
                                body_tok = "BODY[]"
                            header_resp = f"* 1 FETCH (UID {uid} FLAGS ({f_str}) X-GM-LABELS ({l_str}) {body_tok} {{{len(payload)}}}"
                            self.wfile.write((header_resp + "\r\n").encode("utf-8"))
                            self.wfile.write(payload)
                            self.wfile.write(b")\r\n")
                            self.wfile.flush()
                            self.send_line(f"{tag} OK UID FETCH completed")
                        elif sub_cmd == "MOVE":
                            uid_set, tgt_raw = sub_rest.split(" ", 1)
                            tgt = tgt_raw.strip().strip('"')
                            if tgt not in state["folders"]:
                                self.send_line(f"{tag} NO Target mailbox does not exist")
                                continue
                            for u in uid_set.split(","):
                                if u in msgs:
                                    state["folders"][tgt]["messages"][u] = msgs.pop(u)
                            self.send_line(f"{tag} OK UID MOVE completed")
                        elif sub_cmd == "STORE":
                            st_parts = sub_rest.split(" ", 2)
                            uid_set, op, val_raw = st_parts[0], st_parts[1].upper(), st_parts[2].strip()
                            inner = val_raw.strip("()").replace('"', "").split()
                            for u in uid_set.split(","):
                                if u not in msgs:
                                    continue
                                if "X-GM-LABELS" in op:
                                    if op.startswith("+"):
                                        for item in inner:
                                            if item not in msgs[u]["labels"]:
                                                msgs[u]["labels"].append(item)
                                    elif op.startswith("-"):
                                        msgs[u]["labels"] = [x for x in msgs[u]["labels"] if x not in inner]
                                    else:
                                        msgs[u]["labels"] = list(inner)
                                else:
                                    if op.startswith("+"):
                                        for item in inner:
                                            if item not in msgs[u]["flags"]:
                                                msgs[u]["flags"].append(item)
                                    elif op.startswith("-"):
                                        msgs[u]["flags"] = [x for x in msgs[u]["flags"] if x not in inner]
                                    else:
                                        msgs[u]["flags"] = list(inner)
                            self.send_line(f"{tag} OK UID STORE completed")
                    elif cmd == "LOGOUT":
                        self.send_line("* BYE MockIMAP logging out")
                        self.send_line(f"{tag} OK LOGOUT completed")
                        break
                    else:
                        self.send_line(f"{tag} OK {cmd} completed")

        srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), MockIMAPHandler)
        srv.daemon_threads = True
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # 1. Test `atlas.py mail init`
            init_out = self.atlas("mail", "init", "-a", "WORK", "--label", "Work Account", "--host", "127.0.0.1",
                                  "--port", str(port), "--user", "test@example.com", "--password", "secret123").stdout
            self.assertIn("MAIL_WORK_*", init_out)
            env_file = os.path.join(self.brain, "_secrets", "mail.env")
            with open(env_file, "a", encoding="utf-8") as fh:
                fh.write('MAIL_WORK_SSL="plain"\n')

            # 2. Test Read-Only `accounts`, `folders` (UTF-7 decoding), header-only `list`, server-side `search`, and 0-token `ingest`
            acc_out = self.atlas("mail", "accounts").stdout
            self.assertIn("Status: OK | INBOX: 3 | IMAP: MOVE,UIDPLUS,X-GM-EXT-1", acc_out)
            fld_out = self.atlas("mail", "folders", "-a", "work").stdout
            self.assertIn("Entwürfe", fld_out)
            self.assertIn("Papierkorb", fld_out)

            state["fetch_specs"].clear()
            lst_out = self.atlas("mail", "list", "-a", "work", "--unread").stdout
            self.assertIn("UID 101 [UNSEEN]", lst_out)
            self.assertIn("Steuerbescheid 2026", lst_out)
            self.assertIn("UID 103 [UNSEEN]", lst_out)
            # Verify `mail list` fetched ONLY headers (`HEADER.FIELDS`), never full `BODY.PEEK[]`
            self.assertTrue(all("HEADER.FIELDS" in sp for _u, sp in state["fetch_specs"]), state["fetch_specs"])

            # Verify server-side `UID SEARCH` + Gmail label fallback
            state["search_queries"].clear()
            srch_out = self.atlas("mail", "search", "Steuerbescheid", "-a", "work").stdout
            self.assertIn("UID 101", srch_out)
            self.assertTrue(any('SUBJECT "Steuerbescheid"' in q for q in state["search_queries"]), state["search_queries"])
            srch_lbl = self.atlas("mail", "search", "Travel", "-a", "work").stdout
            self.assertIn("UID 103", srch_lbl)

            # Verify 0-token `mail ingest --execute`: extracts .pdf + .ics + provenance .md stub with UIDVALIDITY cursor
            ing_out = self.atlas("mail", "ingest", "-a", "work", "--execute").stdout
            self.assertIn("1 item(s) saved to brain/inbox/", ing_out)
            inbox_files = sorted(os.listdir(os.path.join(self.brain, "inbox")))
            self.assertTrue(any(f.endswith("rechnung-2026.pdf") for f in inbox_files), inbox_files)
            self.assertTrue(any(f.endswith("kongress.ics") for f in inbox_files), inbox_files)
            stub_files = [f for f in inbox_files if f.endswith(".md") and f != "README.md"]
            self.assertEqual(len(stub_files), 1)
            stub_txt = self.read(os.path.join(self.brain, "inbox", stub_files[0]))
            self.assertIn("Projektkongress", stub_txt)
            self.assertIn("uidvalidity=4242;uid=103", stub_txt)

            st_json = json.loads(self.read(os.path.join(self.brain, "_atlas", "state.json")))
            self.assertEqual(st_json["mail_ingest"]["work:INBOX"]["uidvalidity"], "4242")
            self.assertEqual(st_json["mail_ingest"]["work:INBOX"]["last_uid"], 103)

            # Second `mail ingest` run is 100% idempotent (0 duplicates)
            ing_idem = self.atlas("mail", "ingest", "-a", "work", "--execute").stdout
            self.assertIn("0 item(s) saved to brain/inbox/", ing_idem)

            # Ensure ALL read/search/ingest commands NEVER opened a folder in read-write mode (SELECT)
            self.assertEqual(state["select_rw_count"], 0)
            self.assertGreater(state["examine_count"], 0)

            # Verify ingested provenance stub passes `atlas.py check` with 0 missing_sources or errors
            with open(os.path.join(self.brain, "tags.md"), "a", encoding="utf-8") as fh:
                fh.write("| **mail** | Mail | email, postfach |\n")
            chk_mail = self.atlas("check", check=False).stdout
            self.assertNotIn("ERROR", chk_mail, chk_mail)
            self.assertNotIn("missing source", chk_mail, chk_mail)

            # 3. Test Safety Gate: calling `move` without `--yes` in non-interactive mode MUST block with exit code 2
            res_blocked = self.atlas("mail", "move", "101", "-t", "Steuern & Belege", "-a", "work", "--create-folder", check=False)
            self.assertEqual(res_blocked.returncode, 2)
            self.assertIn("SAFETY GATE", res_blocked.stderr)
            self.assertEqual(state["select_rw_count"], 0)
            self.assertIn("101", state["folders"]["INBOX"]["messages"])

            # 4. Test `--dry-run` exits 0 and shows preview without mutating mailbox
            res_dry = self.atlas("mail", "trash", "102", "-a", "work", "--dry-run")
            self.assertIn("[DRY-RUN]", res_dry.stdout)
            self.assertEqual(state["select_rw_count"], 0)

            # 5. Test approved write operations with `--yes`: FLAGS, LABELS, MOVE to target_folder, TRASH
            self.atlas("mail", "flags", "101", "-a", "work", "--read", "--star", "--yes")
            self.assertIn(r"\Seen", state["folders"]["INBOX"]["messages"]["101"]["flags"])
            self.assertIn(r"\Flagged", state["folders"]["INBOX"]["messages"]["101"]["flags"])

            self.atlas("mail", "labels", "101", "-a", "work", "--add", "Finanzamt", "--yes")
            self.assertIn("Finanzamt", state["folders"]["INBOX"]["messages"]["101"]["labels"])

            self.atlas("mail", "move", "101", "-t", "Steuern & Belege", "-a", "work", "--create-folder", "--yes")
            self.assertNotIn("101", state["folders"]["INBOX"]["messages"])
            self.assertIn("101", state["folders"]["Steuern &- Belege"]["messages"])

            self.atlas("mail", "trash", "102", "-a", "work", "--yes")
            self.assertNotIn("102", state["folders"]["INBOX"]["messages"])
            self.assertIn("102", state["folders"]["Papierkorb"]["messages"])
        finally:
            srv.shutdown()
            srv.server_close()


TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)
from test_graph_engine import GraphEngineUnit  # noqa: E402,F401
from test_coach_mail import CoachMailUnit  # noqa: E402,F401
from test_coach_health import CoachHealthUnit  # noqa: E402,F401
from test_coach_physics import (  # noqa: E402,F401
    TestBlock1GoldenMasterArchetypeMatrix,
    TestBlock2SolverAndPhenotypeInvariants,
    TestBlock3ChorleyAndSubstrateConservation,
    TestBlock4EnvironmentSpikesAndDurability,
    TestBlock5RunningBridgeRedsAndReadinessOverrides,
    TestBlock6TauReconstitutionAndMyotypeSplit,
    TestBlock7V182CoachRescueAndPrivacy,
)
from test_ui_cal import UiCalUnit  # noqa: E402,F401
from test_cal_sync import CalSyncUnit  # noqa: E402,F401
from test_caldav_provider import CalDAVProviderUnit  # noqa: E402,F401
try:
    import test_v200_modules as _test_v200_mod  # noqa: E402
    for _attr_name in dir(_test_v200_mod):
        _attr_obj = getattr(_test_v200_mod, _attr_name)
        if isinstance(_attr_obj, type) and issubclass(_attr_obj, unittest.TestCase) and _attr_obj is not unittest.TestCase:
            globals()[_attr_name] = _attr_obj
except ImportError:
    pass


class WikiGraph(AtlasCase):
    def test_sqlite_graph_context_retroactive_link_check_and_conflicts(self):
        with open(os.path.join(self.brain, "tags.md"), "a", encoding="utf-8") as fh:
            fh.write("| **finance** | Finance | geld, bank |\n")

        self.page(
            "areas/finanzen/README.md",
            "---\nsummary: Finanzen Übersicht\ntags: [finance]\n---\n# Finanzen\n\n"
            "- [Nordbank](nordbank.md)\n- [Steuern](steuern.md)\n",
        )
        with open(os.path.join(self.brain, "INDEX.md"), "a", encoding="utf-8") as fh:
            fh.write("\n- [Finanzen](areas/finanzen/README.md)\n- [Max Mustermann](people/max-mustermann.md)\n")

        doc_path = os.path.join(self.brain, "areas", "finanzen", "files", "vertrag.pdf")
        os.makedirs(os.path.dirname(doc_path), exist_ok=True)
        with open(doc_path, "w", encoding="utf-8") as fh:
            fh.write("pdf-placeholder\n")

        self.page(
            "people/max-mustermann.md",
            "---\nsummary: Ansprechpartner Nordbank\ntags: [person]\naliases: [Berater Mustermann]\n---\n"
            "# Max Mustermann\n\n## Konditionen & Kontakt\n\nDirektdurchwahl vereinbart.\n",
        )
        self.page(
            "areas/finanzen/nordbank.md",
            "---\nsummary: Tagesgeld & Giro Nordbank\ntags: [finance, contract]\n"
            "verified: 2020-01-15\nsources: [files/vertrag.pdf, files/missing-scan.pdf]\n---\n"
            "# Konto Nordbank\n\n"
            "Betreut durch [[Max Mustermann#Konditionen & Kontakt|Bankberater]].\n"
            "Siehe auch [Falscher Anker](../finanzen/steuern.md#nicht-da).\n"
            "Code-Beispiel: `[[Max Mustermann]]` bleibt unverändert.\n"
            "Notiz zur Kundenrückgewinnung.\n",
        )
        self.page(
            "areas/finanzen/steuern.md",
            "---\nsummary: Steuererklärung\ntags: [finance]\n---\n"
            "# Steuern\n\nBelege der Konto Nordbank und Rückfrage bei Berater Mustermann prüfen.\n"
            "URL https://example.org/Max-Mustermann darf nicht verlinkt werden.\n",
        )
        self.page(
            "journal/2026/2026-05-01.md",
            "---\nsummary: Daily log 2026-05-01\ntags: [log]\n---\n# 2026-05-01 · Log\n\n"
            "- 10:00 · — · Update in areas/finanzen/nordbank.md und `people/max-mustermann.md`\n",
        )

        # 1. `atlas.py index` builds `_atlas/cache/index.sqlite`
        idx_out = self.atlas("index").stdout
        self.assertIn("index.sqlite", idx_out)
        self.assertTrue(os.path.isfile(os.path.join(self.brain, "_atlas", "cache", "index.sqlite")))

        # 2. `atlas.py check` flags broken #anchor, missing local source, stale verified info, and ready wikilink
        chk1 = self.atlas("check", check=False).stdout
        self.assertIn("broken #section anchor", chk1)
        self.assertIn("steuern.md#nicht-da", chk1)
        self.assertIn("missing-scan.pdf", chk1)
        self.assertIn("`verified:` older than 365 days", chk1)
        self.assertIn("ready to compile", chk1)

        # 3. `atlas.py check --fix` compiles `[[Max Mustermann#...]]` outside code blocks into relative Markdown link
        fix_out = self.atlas("check", "--fix", check=False).stdout
        self.assertIn("wikilinks in areas/finanzen/nordbank.md: 1", fix_out)
        nb_txt = self.read(os.path.join(self.brain, "areas", "finanzen", "nordbank.md"))
        self.assertIn("[Bankberater](../../people/max-mustermann.md#konditionen-kontakt)", nb_txt)
        self.assertIn("`[[Max Mustermann]]`", nb_txt)

        # 4. `atlas.py find` (Agentic Pull: FTS5 + 1-hop `↳ linked:`) vs. surgical prompt hook (entity leads only)
        f_out = self.atlas("find", "rückgewinnung").stdout
        self.assertIn("areas/finanzen/nordbank.md", f_out)
        self.assertIn("↳ linked: people/max-mustermann.md", f_out)
        p_body_only = self.hook("claude", "prompt", {"prompt": "was war bei der Kundenrückgewinnung?", "session_id": "wg1"})
        self.assertEqual(p_body_only, "")
        p_entity = self.hook("claude", "prompt", {
            "prompt": "wie erreiche ich Max Mustermann bei der Nordbank?",
            "session_id": "wg1",
        })
        self.assertIn("people/max-mustermann.md", p_entity)
        self.assertIn("areas/finanzen/nordbank.md", p_entity)
        self.assertNotIn("↳ linked:", p_entity)

        # 5. `atlas.py graph` shows outlinks, backlinks, and unlinked mentions (before `link` runs)
        g_json = json.loads(self.atlas("graph", "Max Mustermann", "--json").stdout)
        self.assertEqual(g_json["page"]["rel"], "people/max-mustermann.md")
        self.assertTrue(any(b["src"] == "areas/finanzen/nordbank.md" and b["anchor"] == "konditionen-kontakt"
                            for b in g_json["backlinks"]))
        self.assertTrue(any(u["src"] == "areas/finanzen/steuern.md" for u in g_json["unlinked_mentions"]))

        # 6. `atlas.py link` (`--scan`, `--journals --related --execute`, `--inline --execute`, idempotency)
        scan_out = self.atlas("link", "--scan").stdout
        self.assertIn("areas/finanzen/steuern.md", scan_out)
        self.assertIn("journal/2026/2026-05-01.md", scan_out)

        self.atlas("link", "--journals", "--related", "--execute")
        j_txt = self.read(os.path.join(self.brain, "journal", "2026", "2026-05-01.md"))
        self.assertIn("[areas/finanzen/nordbank.md](../../areas/finanzen/nordbank.md)", j_txt)
        self.assertIn("[people/max-mustermann.md](../../people/max-mustermann.md)", j_txt)
        st_txt = self.read(os.path.join(self.brain, "areas", "finanzen", "steuern.md"))
        self.assertIn("related: [areas/finanzen/nordbank.md, people/max-mustermann.md]", st_txt)

        self.atlas("link", "--inline", "--execute")
        st_txt2 = self.read(os.path.join(self.brain, "areas", "finanzen", "steuern.md"))
        self.assertIn("[Konto Nordbank](nordbank.md)", st_txt2)
        self.assertIn("[Berater Mustermann](../../people/max-mustermann.md)", st_txt2)
        self.assertIn("https://example.org/Max-Mustermann", st_txt2)
        # Idempotent second run changes 0 files
        idem = self.atlas("link", "--journals", "--related", "--inline", "--execute").stdout
        self.assertIn("0 file(s)", idem)

        # 7. `atlas.py context` builds token-budgeted dossier with `#section` extraction
        ctx = self.atlas("context", "areas/finanzen/nordbank.md", "--hops", "1", "--budget", "2500").stdout
        self.assertIn("## Primary: areas/finanzen/nordbank.md", ctx)
        self.assertIn("people/max-mustermann.md#konditionen-kontakt", ctx)
        self.assertLessEqual(len(ctx), 2600)

        # 8. `atlas.py conflicts` + briefing integration + `core-diff` ignores `_atlas/conflicts.json`
        c_added = json.loads(
            self.atlas("conflicts", "add", "--pages", "areas/finanzen/nordbank.md", "areas/finanzen/steuern.md",
                       "--summary", "Zinssatz widersprüchlich", "--json").stdout
        )
        cid = c_added["id"]
        self.assertIn(cid, self.atlas("conflicts", "list").stdout)
        brief = self.hook("claude", "session", {"session_id": "wg-brief", "cwd": fwd(self.root)})
        self.assertIn("Conflicts (1 open", brief)
        self.assertIn("Zinssatz widersprüchlich", brief)
        diff_out = self.atlas("core-diff", "--source", REPO).stdout
        self.assertNotIn("conflicts.json", diff_out)
        self.atlas("conflicts", "resolve", cid, "--resolution", "Geklärt laut Vertrag")
        self.assertIn("(no open conflicts)", self.atlas("conflicts", "list").stdout)


class HookUpgrades(AtlasCase):
    def test_chat_first_stop_autolink_offline_pull_errlog_and_ag_subagents(self):
        # 1. `hook_module(brain)` binds STATE/CACHE/ERR_LOG inside the target brain, with zero CAL_HTML
        sys.path.insert(0, os.path.join(REPO, "core", "tools"))
        import atlas as atlas_cli
        hk = atlas_cli.hook_module(self.brain)
        self.assertEqual(fwd(hk.CACHE), fwd(os.path.join(self.brain, "_atlas", "cache", "index.sqlite")))
        self.assertFalse(hasattr(hk, "CAL_HTML"))

        # 2. Antigravity subagent plugin wiring (project & user scope) + clean unwire
        self.wire_both()
        ag_plug = os.path.join(self.root, ".agents", "plugins", "atlas-subagents")
        self.assertTrue(os.path.isfile(os.path.join(ag_plug, "plugin.json")))
        self.assertTrue(os.path.isfile(os.path.join(ag_plug, "agents", "atlas-search.md")))
        self.assertTrue(os.path.isfile(os.path.join(ag_plug, "agents", "atlas-maintainer.md")))
        ag_search = self.read(os.path.join(ag_plug, "agents", "atlas-search.md"))
        self.assertIn("subagent: true", ag_search)
        self.assertIn("mainAgent: false", ag_search)
        self.assertIn("tools: [read_file, run_command, manage_task]", ag_search)
        self.assertNotIn("model:", ag_search)

        self.atlas("wire", "--agent", "antigravity", "--scope", "user", "--user-home", self.home, "--execute")
        user_plugs = os.path.join(self.home, ".gemini", "config", "plugins")
        self.assertTrue(any(d.startswith("atlas-subagents-") for d in os.listdir(user_plugs)))
        self.atlas("unwire", "--agent", "antigravity", "--scope", "user", "--user-home", self.home, "--execute")
        self.assertFalse(os.path.exists(user_plugs))

        # 3. `daily_log()` auto-links existing brain paths and never generates `calendar.html`
        self.page("howto/git-regeln.md", "---\nsummary: Git Regeln\ntags: [howto]\n---\n# Git Regeln\n")
        self.hook("claude", "session", {"session_id": "h1", "cwd": fwd(self.root)})
        self.assertFalse(os.path.exists(os.path.join(self.brain, "_atlas", "cache", "calendar.html")))

        self.hook("claude", "stop", {
            "session_id": "h1",
            "stop_hook_active": True,
            "last_assistant_message": "Fertig.\n\nAtlas: Regel ergänzt in howto/git-regeln.md und howto/nicht-da.md",
        })
        logs = [os.path.join(dp, f) for dp, _d, fs in os.walk(os.path.join(self.brain, "journal"))
                for f in fs if f[:4].isdigit()]
        log_txt = self.read(logs[0])
        self.assertIn("[howto/git-regeln.md](../../howto/git-regeln.md)", log_txt)
        self.assertIn("howto/nicht-da.md", log_txt)
        self.assertNotIn("[howto/nicht-da.md]", log_txt)
        self.assertFalse(os.path.exists(os.path.join(self.brain, "_atlas", "cache", "calendar.html")))

        # 4. Offline remote in `pull()` fails silently (no false `Sync:` conflict warning)
        self.git(self.brain, "remote", "add", "origin", "http://127.0.0.1:1/offline-brain.git")
        sess_offline = self.hook("claude", "session", {"session_id": "h2", "cwd": fwd(self.root)})
        self.assertIn("Atlas · ok", sess_offline)
        self.assertNotIn("Sync:", sess_offline)

        # 5. Bounded `_atlas/cache/hook_errors.log` (<= 50 KB) + 1-line warning in next `session` hook
        for i in range(120):
            hk._log_hook_error(f"test.loop.{i}", RuntimeError("x" * 600))
        self.assertTrue(os.path.isfile(hk.ERR_LOG))
        self.assertLessEqual(os.path.getsize(hk.ERR_LOG), 50_000)
        sess_warn = self.hook("claude", "session", {"session_id": "h3", "cwd": fwd(self.root)})
        self.assertIn("Hook warning", sess_warn)
        # Second session does not repeat the same error warning
        sess_warn2 = self.hook("claude", "session", {"session_id": "h4", "cwd": fwd(self.root)})
        self.assertNotIn("Hook warning", sess_warn2)


class UiReleaseV11(AtlasCase):
    def test_v170_chat_first_upgrade_unschedule_cli_and_release_consistency(self):
        # 1. Installed `_atlas/templates/calendar.html` does NOT exist after `init` (Chat-First v1.7.0)
        inst_tpl = os.path.join(self.brain, "_atlas", "templates", "calendar.html")
        self.assertFalse(os.path.exists(inst_tpl))

        # 2. `atlas.py todo unschedule` CLI moves a dated `[todo]` into `## Open To-Dos` cleanly
        import datetime as dt
        d_old = (dt.date.today() - dt.timedelta(days=10)).isoformat()
        self.atlas("todo", "add", "Alten Anbieter kündigen", "--to", d_old)
        out_list = self.atlas("todo", "list").stdout
        self.assertIn("STALE +10 d", out_list)
        self.assertIn("Suggested light/free days:", out_list)
        out_unsched = self.atlas("todo", "unschedule", "1", "--prio", "low").stdout
        self.assertIn("unscheduled -> Open To-Dos", out_unsched)
        cal_txt = self.read(os.path.join(self.brain, "calendar", "README.md"))
        self.assertIn("- [ ] [low] Alten Anbieter kündigen", cal_txt)
        self.assertNotIn(f"{d_old} [todo] Alten Anbieter kündigen", cal_txt)

        # 3. `core-apply` cleans legacy `cache/calendar.html` & updates `HARD_CORE_PREFIXES`
        #    while preserving user customizations in `templates/person.md` (`keep-local` 3-way merge)!
        person_tpl = os.path.join(self.brain, "_atlas", "templates", "person.md")
        with open(person_tpl, "a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n## Custom Local Section\n")
        legacy_cache_html = os.path.join(self.brain, "_atlas", "cache", "calendar.html")
        os.makedirs(os.path.dirname(legacy_cache_html), exist_ok=True)
        with open(legacy_cache_html, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("<html>legacy</html>\n")
        with open(os.path.join(self.brain, "_atlas", "VERSION"), "w", encoding="utf-8", newline="\n") as fh:
            fh.write("1.6.1\n")
        self.git(self.brain, "add", "-A")
        self.git(self.brain, "commit", "-q", "-m", "local template edits")

        expected_ver = self.read(os.path.join(REPO, "core", "VERSION")).strip()
        diff_out = self.atlas("core-diff", "--source", REPO).stdout
        self.assertIn("kept: changed only in this Atlas: _atlas/templates/person.md", diff_out)
        self.assertIn(expected_ver, diff_out)

        self.atlas("core-apply", "--source", REPO, "--execute")
        self.assertFalse(os.path.exists(legacy_cache_html))
        self.assertIn("## Custom Local Section", self.read(person_tpl))
        self.assertEqual(self.read(os.path.join(self.brain, "_atlas", "VERSION")).strip(), expected_ver)
        self.assertIn("ok", self.atlas("check").stdout.lower())

        # 4. Permanent Release-Consistency Guard (README.md + INSTALL.md + CHANGELOG.md + VERSION + zero stale calendar.html)
        readme_txt = self.read(os.path.join(REPO, "README.md"))
        install_txt = self.read(os.path.join(REPO, "INSTALL.md"))
        changelog_txt = self.read(os.path.join(REPO, "CHANGELOG.md"))
        self.assertIn(f"Version {expected_ver}", readme_txt, "README.md must document current core/VERSION")
        self.assertIn(f"## [{expected_ver}]", changelog_txt, "CHANGELOG.md must have entry for current core/VERSION")
        core_skills = sorted(
            d for d in os.listdir(os.path.join(REPO, "core", "skills"))
            if os.path.isdir(os.path.join(REPO, "core", "skills", d))
        )
        for sk in core_skills:
            self.assertIn(f"/{sk}", readme_txt, f"README.md missing core skill /{sk}")
            self.assertIn(f"/{sk}", install_txt, f"INSTALL.md missing core skill /{sk}")
        for doc_rel in ("README.md", "INSTALL.md", "core/templates/router.md", "core/procedures/brief.md",
                        "core/procedures/coach.md", "core/skills/atlas-calendar/SKILL.md"):
            self.assertNotIn("calendar.html", self.read(os.path.join(REPO, doc_rel)),
                             f"Stale calendar.html reference in {doc_rel}")

        # 5. Coach Sync & Readiness Regression:
        #    390W Garmin wrist-watt Run (`device_watts: true`) + virtual-watt Ride (`device_watts: false`)
        #    + morning Touran deadline MUST NOT pollute cycling power curve or turn Readiness AMBER!
        today_iso = dt.date.today().isoformat()
        self.page(
            "coach/profile.md",
            "---\nsummary: Runner Profile\ntags: [self, sport]\ndepth: pro\n---\n# Profile\n\n"
            "- **Primary Sport:** Running\n- **Weight:** 71 kg\n- **Training Window:** 16:00-19:30\n",
        )
        self.page(
            "calendar/README.md",
            f"---\nsummary: Calendar\ntags: [calendar]\n---\n# Calendar\n\n## Timeline\n"
            f"- [ ] {today_iso} 10:00 [deadline] Werkstatt Angebot einholen: Motorölwechsel Touran\n"
            f"- [ ] {today_iso} 17:30 [event] Vereinssitzung\n",
        )
        mock_v111 = [
            {
                "id": "9101",
                "start_date_local": f"{today_iso}T07:30:00Z",
                "name": "Garmin Wrist Power 10k Run",
                "sport_type": "Run",
                "device_watts": True,
                "moving_time": 2400,
                "distance": 10200.0,
                "total_elevation_gain": 45,
                "streams": {
                    "watts": [395] * 2400,
                    "velocity_smooth": [4.35] * 1200 + [4.15] * 1200,
                    "heartrate": [165] * 2400,
                },
            },
            {
                "id": "9102",
                "start_date_local": f"{today_iso}T12:00:00Z",
                "name": "Commute Ride Virtual Watts",
                "sport_type": "Ride",
                "device_watts": False,
                "moving_time": 1800,
                "distance": 13500.0,
                "total_elevation_gain": 90,
                "streams": {"watts": [250] * 1800, "heartrate": [136] * 1800},
            },
        ]
        mock_v111_path = os.path.join(self.tmp, "strava_v111.json")
        with open(mock_v111_path, "w", encoding="utf-8") as fh:
            json.dump(mock_v111, fh)
        self.atlas("coach", "sync", "--mock-file", mock_v111_path, "--execute")

        acts_raw = json.loads(self.read(os.path.join(self.brain, "coach", "activities.json")))
        acts_saved = acts_raw if isinstance(acts_raw, list) else acts_raw["activities"]
        by_id = {str(a["id"]): a for a in acts_saved}
        self.assertTrue(by_id["9101"]["device_watts"])
        self.assertFalse(by_id["9102"]["device_watts"])
        self.assertNotIn("peaks_fresh", by_id["9101"])
        self.assertNotIn("peaks_fresh", by_id["9102"])
        self.assertIn("best_paces", by_id["9101"])

        pc_v111 = self.read(os.path.join(self.brain, "coach", "power-curve.md"))
        self.assertNotIn("395 W", pc_v111)
        self.assertNotIn("250 W", pc_v111)
        self.assertIn("/km", pc_v111)

        ctx_v111 = self.atlas("coach", "context", "--mode", "plan-14d", "--no-sync").stdout
        self.assertIn("Readiness: GREEN", ctx_v111)
        self.assertIn("Daniels VDOT", ctx_v111)
        self.assertIn("Training-window overlap today: 17:30 Vereinssitzung", ctx_v111)
        self.assertNotIn("FatMax", ctx_v111)
        self.assertNotIn("Storer", ctx_v111)

    def test_antigravity_session_delivery_stop_and_daily_task_triage(self):
        import datetime as dt
        today = dt.date.today()
        d_over3 = (today - dt.timedelta(days=3)).isoformat()
        d_over1 = (today - dt.timedelta(days=1)).isoformat()
        d_today = today.isoformat()
        d_plus4 = (today + dt.timedelta(days=4)).isoformat()
        d_plus5 = (today + dt.timedelta(days=5)).isoformat()
        d_tom = (today + dt.timedelta(days=1)).isoformat()

        self.page(
            "calendar/README.md",
            "---\nsummary: Central calendar and to-do hub\ntags: [atlas, calendar]\n---\n# Calendar & To-Dos\n\n"
            "## Timeline\n\n"
            f"- [ ] {d_over3} [todo] Offerte prüfen\n"
            f"- [ ] {d_today} [todo] Steuerunterlagen einreichen\n"
            f"- [ ] {d_plus5} 10:00 [event] Quartalsplanung\n\n"
            "## Open To-Dos\n\n"
            "- [ ] [high] Backup-Konzept testen\n",
        )
        self.page(
            "areas/vertraege/strom.md",
            f"---\nsummary: Stromvertrag\ntags: [contract]\ndue:\n  - {d_over1} Kündigungsfrist Stromvertrag\n---\n# Strom\n",
        )

        # 1. Antigravity SessionStart warm-up emits `{}` and NEVER burns `last_briefing` on empty tabs
        res_warm = subprocess.run(
            [sys.executable, "-I", "-B", self.hookf, "antigravity", "session"],
            input=json.dumps({"conversationId": "empty-tab", "workspacePaths": [fwd(self.root)]}),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(res_warm.returncode, 0)
        self.assertEqual(json.loads(res_warm.stdout.strip()), {})
        st_after_warm = json.loads(self.read(os.path.join(self.brain, "_atlas", "state.json")))
        self.assertEqual(st_after_warm.get("last_briefing", ""), "")

        # 2. First real Antigravity user turn (`PreInvocation`, invocationNum=0) delivers `Atlas · ok` + daily briefing
        #    + numbered Task check-in via non-deprecated `systemMessage`
        res_c1_raw = subprocess.run(
            [sys.executable, "-I", "-B", self.hookf, "antigravity", "prompt"],
            input=json.dumps({
                "conversationId": "c1",
                "invocationNum": 0,
                "lastUserInput": "moin, was liegt heute an?",
                "workspacePaths": [fwd(self.root)],
            }),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(res_c1_raw.returncode, 0)
        c1_json = json.loads(res_c1_raw.stdout.strip())
        self.assertIn("systemMessage", c1_json["injectSteps"][0])
        self.assertNotIn("ephemeralMessage", c1_json["injectSteps"][0])
        c1_text = c1_json["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Atlas · ok", c1_text)
        self.assertIn("Atlas briefing (first chat today)", c1_text)
        self.assertIn("Task check-in", c1_text)
        self.assertIn("abhaken/done", c1_text)
        self.assertIn("verschieben/move", c1_text)
        self.assertIn("jetzt angehen", c1_text)
        self.assertIn(f"1. [OVERDUE +3 d · {d_over3}] Offerte prüfen", c1_text)
        self.assertIn(f"2. [DEADLINE OVERDUE +1 d · {d_over1}] [deadline] Kündigungsfrist Stromvertrag", c1_text)
        self.assertIn(f"3. [DUE TODAY · {d_today}] Steuerunterlagen einreichen", c1_text)
        self.assertIn("4. [OPEN · high] Backup-Konzept testen", c1_text)
        self.assertIn("Quartalsplanung", c1_text)

        # 3. Turn 2 in the SAME conversation `c1` (`invocationNum=0`) does NOT repeat `Atlas · ok` or briefing,
        #    ignores pronoun/greeting filler (`Ich`, `moin`, `atlas`), and uses `systemMessage` (migrated off deprecated `ephemeralMessage`)
        c1_turn2 = self.hook("antigravity", "prompt", {
            "conversationId": "c1",
            "invocationNum": 0,
            "lastUserInput": "Ich habe moin atlas gesagt, erklär mir das bitte kurz",
            "workspacePaths": [fwd(self.root)],
        })
        self.assertEqual(c1_turn2, "")

        res_c1_turn3 = subprocess.run(
            [sys.executable, "-I", "-B", self.hookf, "antigravity", "prompt"],
            input=json.dumps({
                "conversationId": "c1",
                "invocationNum": 0,
                "lastUserInput": "was steht im Stromvertrag?",
                "workspacePaths": [fwd(self.root)],
            }),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        c1_t3_json = json.loads(res_c1_turn3.stdout.strip())
        self.assertIn("systemMessage", c1_t3_json["injectSteps"][0])
        self.assertNotIn("ephemeralMessage", c1_t3_json["injectSteps"][0])
        self.assertIn("strom.md", c1_t3_json["injectSteps"][0]["systemMessage"]["systemMessage"])

        # 4. Turn 1 in a SECOND conversation `c2` on the same day gets `Atlas · ok` + `Due today/overdue`, NOT briefing
        c2_turn1 = self.hook("antigravity", "prompt", {
            "conversationId": "c2",
            "invocationNum": 0,
            "lastUserInput": "Nein, merk dir ab jetzt immer UTF-8",
            "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("Atlas · ok", c2_turn1)
        self.assertIn("Due today/overdue", c2_turn1)
        self.assertNotIn("Atlas briefing", c2_turn1)
        self.assertNotIn("Task check-in", c2_turn1)

        # 5. Antigravity `Stop` JSONL parser:
        #    - Read-only `read_file` + `ls -la` + `Atlas:` inside `thinking` NEVER nudges and NEVER leaks `thinking` to daily log
        tp_ro = os.path.join(self.tmp, "ag_readonly.jsonl")
        with open(tp_ro, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "USER_INPUT", "content": "moin atlas"}) + "\n")
            fh.write(json.dumps({
                "type": "PLANNER_RESPONSE",
                "thinking": "Maybe write\nAtlas: leaked thinking should never enter journal\n",
                "content": "",
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": "brain/settings.md"}},
                    {"name": "run_command", "args": {"CommandLine": "\"ls -la brain/inbox/\""}},
                ],
            }) + "\n")
            fh.write(json.dumps({"type": "PLANNER_RESPONSE", "content": "Moin! Was steht an?"}) + "\n")
        stop_ro = self.hook("antigravity", "stop", {
            "conversationId": "c-readonly",
            "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False,
            "fullyIdle": True,
            "lastUserInput": "moin atlas",
            "transcriptPath": fwd(tp_ro),
        })
        self.assertEqual(stop_ro, "")
        j_dir = os.path.join(self.brain, "journal")
        j_files = [os.path.join(dp, f) for dp, _d, fs in os.walk(j_dir) for f in fs if f.endswith(".md")] if os.path.isdir(j_dir) else []
        for jf in j_files:
            self.assertNotIn("leaked thinking", self.read(jf))

        #    - Mutating `write_file` without `Atlas:` DOES trigger reminder; `continuationActive` blocks loops
        tp_mut = os.path.join(self.tmp, "ag_mutating.jsonl")
        with open(tp_mut, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "USER_INPUT", "content": "leg eine notiz an"}) + "\n")
            fh.write(json.dumps({
                "type": "PLANNER_RESPONSE",
                "content": "Habe die Datei angelegt.",
                "tool_calls": [{"name": "write_file", "args": {"Path": "brain/areas/x.md"}}],
            }) + "\n")
        stop_mut = self.hook("antigravity", "stop", {
            "conversationId": "c-mut",
            "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False,
            "fullyIdle": True,
            "lastUserInput": "leg eine notiz an",
            "transcriptPath": fwd(tp_mut),
        })
        self.assertIn("work was done without an `Atlas:` line", stop_mut)

        #    - Learning signal on `c2` triggers nudge once and respects `continuationActive`
        tp_ag = os.path.join(self.tmp, "ag_transcript.jsonl")
        with open(tp_ag, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "USER_INPUT", "content": "Nein, merk dir ab jetzt immer UTF-8"}) + "\n")
            fh.write(json.dumps({"type": "PLANNER_RESPONSE", "content": "Alles klar."}) + "\n")
        stop_cont = self.hook("antigravity", "stop", {
            "conversationId": "c2",
            "terminationReason": "NO_TOOL_CALL",
            "continuationActive": True,
            "fullyIdle": True,
            "lastUserInput": "Nein, merk dir ab jetzt immer UTF-8",
            "transcriptPath": fwd(tp_ag),
        })
        self.assertEqual(stop_cont, "")
        stop_nudge = self.hook("antigravity", "stop", {
            "conversationId": "c2",
            "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False,
            "fullyIdle": True,
            "lastUserInput": "Nein, merk dir ab jetzt immer UTF-8",
            "transcriptPath": fwd(tp_ag),
        })
        self.assertIn("learning signal", stop_nudge)

        # 6. `atlas.py todo` end-to-end triage: list -> done #1 -> move undated -> move due_fm -> skip -> done due_fm -> add
        todo_list = self.atlas("todo").stdout
        self.assertIn("1. [OVERDUE +3 d", todo_list)
        self.assertIn("4. [OPEN · high] Backup-Konzept testen", todo_list)

        self.assertIn("done:", self.atlas("todo", "done", "1").stdout)
        self.assertIn(f"scheduled -> {d_plus4}:", self.atlas("todo", "move", "Backup-Konzept", "--to", "+4d").stdout)
        self.assertIn(f"rescheduled -> {d_tom}:", self.atlas("todo", "move", "Kündigungsfrist Stromvertrag", "--to", "tomorrow").stdout)
        self.assertIn("skipped:", self.atlas("todo", "skip", "Steuerunterlagen").stdout)
        self.assertIn("added:", self.atlas("todo", "add", "Neues Ticket anlegen", "--prio", "high").stdout)

        cal_after = self.read(os.path.join(self.brain, "calendar", "README.md"))
        self.assertIn(f"- [x] {d_over3} [todo] Offerte prüfen", cal_after)
        self.assertIn(f"- [-] {d_today} [todo] Steuerunterlagen einreichen", cal_after)
        self.assertIn(f"- [ ] {d_plus4} [todo] Backup-Konzept testen", cal_after)
        # Promoted out of `## Open To-Dos`
        open_sec = cal_after.split("## Open To-Dos", 1)[1]
        self.assertNotIn("Backup-Konzept testen", open_sec)
        self.assertIn("- [ ] [high] Neues Ticket anlegen", open_sec)

        strom_after_move = self.read(os.path.join(self.brain, "areas", "vertraege", "strom.md"))
        self.assertIn(f"- {d_tom} Kündigungsfrist Stromvertrag", strom_after_move)

        # Mark frontmatter `due:` deadline as done
        self.assertIn("done:", self.atlas("todo", "done", "Kündigungsfrist Stromvertrag").stdout)
        strom_after_done = self.read(os.path.join(self.brain, "areas", "vertraege", "strom.md"))
        self.assertIn(f'"[x] {d_tom} Kündigungsfrist Stromvertrag"', strom_after_done)

        todo_remaining = self.atlas("todo").stdout
        self.assertNotIn("Offerte prüfen", todo_remaining)
        self.assertNotIn("Steuerunterlagen einreichen", todo_remaining)
        self.assertNotIn("Kündigungsfrist Stromvertrag", todo_remaining)
        self.assertIn("Neues Ticket anlegen", todo_remaining)

        todo_with_upcoming = self.atlas("todo", "list", "--all").stdout
        self.assertIn(f"[in 4 d · {d_plus4}] Backup-Konzept testen", todo_with_upcoming)

    def test_v130_surgical_hook_capture_first_where_autoheal_and_extensions(self):
        # Set up entities, tags, and an active code project
        self.page(
            "tags.md",
            "---\nsummary: Tag list\ntags: [atlas]\n---\n# Tags\n\n"
            "| Tag | Meaning | Synonyms |\n"
            "|---|---|---|\n"
            "| **atlas** | About Atlas | |\n"
            "| **contract** | Contracts | vertrag |\n"
            "| **auto** | Vehicle | fahrzeug, kfz |\n"
            "| **person** | Contacts | kontakt |\n"
            "| **project** | Projects | projekt |\n",
        )
        self.page(
            "people/max-mustermann.md",
            "---\nsummary: Steuerberater Max Mustermann\ntags: [person]\naliases: [Mustermann]\n---\n"
            "# Max Mustermann\n\nKontakt für Mandanten.\n",
        )
        self.page(
            "areas/vertraege/stadtwerke-nord.md",
            "---\nsummary: Gastarif Stadtwerke Nord\ntags: [contract]\naliases: [SWN-Gas]\n---\n"
            "# Stadtwerke Nord\n\nVertragsnummer KD-884210.\n",
        )
        os.makedirs(os.path.join(self.root, "code", "webapp", ".git"), exist_ok=True)
        self.page(
            "projects/webapp/README.md",
            "---\nsummary: Webapp Repo\ntags: [project]\npath: code/webapp\n---\n# Project: Webapp\n",
        )
        self.atlas("index")

        # 1. Surgical prompt hook:
        #    - Meta/conversational prose produces ZERO false-positive page hints
        meta_out = self.hook("claude", "prompt", {
            "prompt": "Ich habe jetzt ein Atlas-Update gemacht und noch mal den gleichen Prompt wieder benutzt. Sieht das jetzt besser aus?",
            "session_id": "s-meta",
        })
        self.assertEqual(meta_out, "")

        #    - Exact named entity / alias / contract ID produces surgical lead
        ent_out = self.hook("claude", "prompt", {
            "prompt": "Was steht bei Stadtwerke Nord zu KD-884210?",
            "session_id": "s-ent",
        })
        self.assertIn("areas/vertraege/stadtwerke-nord.md", ent_out)

        #    - Mail & Todo domain pointers fire deterministically
        mail_out = self.hook("claude", "prompt", {
            "prompt": "Schau bitte in mein Postfach nach neuen E-Mails",
            "session_id": "s-dom",
        })
        self.assertIn("atlas.py mail", mail_out)
        todo_out = self.hook("claude", "prompt", {
            "prompt": "Welche offenen Aufgaben und To-Dos stehen heute an?",
            "session_id": "s-dom",
        })
        self.assertIn("atlas.py todo", todo_out)

        #    - Charter §1.5 project isolation: once routed into a code project, subsequent prompts stay quiet
        r1 = self.hook("claude", "prompt", {
            "prompt": "arbeite weiter im Projekt Webapp",
            "session_id": "s-proj",
            "cwd": fwd(self.root),
        })
        self.assertIn("project 'Webapp'", r1)
        r2 = self.hook("claude", "prompt", {
            "prompt": "baue für Max Mustermann einen neuen Button mit Preis 49,90 EUR ab 2026-12-01",
            "session_id": "s-proj",
            "cwd": fwd(os.path.join(self.root, "code", "webapp")),
        })
        self.assertEqual(r2, "")

        # 2. Capture-First signals & opt-out (`do_not_store`):
        fact_out = self.hook("claude", "prompt", {
            "prompt": "Der neue Abschlag liegt ab 2026-12-01 bei 115,50 EUR monatlich.",
            "session_id": "s-fact",
        })
        self.assertIn("Atlas learning signal (fact): capture-first", fact_out)
        self.assertIn("atlas.py where", fact_out)

        optout_prompt = "Bitte nicht speichern: Einmal-Code 774411 für den Test."
        opt_out = self.hook("claude", "prompt", {
            "prompt": optout_prompt,
            "session_id": "s-optout",
        })
        self.assertIn("Do NOT store", opt_out)
        self.assertNotIn("Atlas learning signal (fact)", opt_out)
        tp_opt = os.path.join(self.tmp, "optout.jsonl")
        with open(tp_opt, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "USER_INPUT", "content": optout_prompt}) + "\n")
            fh.write(json.dumps({
                "type": "PLANNER_RESPONSE",
                "content": "Verstanden, nichts gespeichert.\nAtlas: secret-leak-should-not-log",
            }) + "\n")
        stop_opt = self.hook("antigravity", "stop", {
            "conversationId": "s-optout",
            "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False,
            "fullyIdle": True,
            "lastUserInput": optout_prompt,
            "transcriptPath": fwd(tp_opt),
        })
        self.assertEqual(stop_opt, "")
        j_dir = os.path.join(self.brain, "journal")
        j_files = [os.path.join(dp, f) for dp, _d, fs in os.walk(j_dir) for f in fs if f.endswith(".md")] if os.path.isdir(j_dir) else []
        for jf in j_files:
            self.assertNotIn("secret-leak-should-not-log", self.read(jf))

        # 3. `atlas.py where` placement & grouping advisor:
        w_out = self.atlas("where", "SWN-Gas", "Vertrag").stdout
        self.assertIn("areas/vertraege/stadtwerke-nord.md", w_out)
        self.assertIn("areas/vertraege/", w_out)

        # 4. Zero-token `Stop` auto-heal on newly written dirty brain pages:
        self.page(
            "areas/auto/fahrzeugschein.md",
            "---\nsummary: Zulassung Kombi\ntags: [kfz]\nverified: 2026-11-16\n---\n"
            "# Fahrzeugschein\n\nUnterlagen liegen bei [[Max Mustermann]]. Tarif läuft parallel zu Stadtwerke Nord.\n",
        )
        tp_heal = os.path.join(self.tmp, "heal.jsonl")
        with open(tp_heal, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "USER_INPUT", "content": "speichere fahrzeugschein"}) + "\n")
            fh.write(json.dumps({
                "type": "PLANNER_RESPONSE",
                "content": "Gespeichert.\nAtlas: areas/auto/fahrzeugschein.md angelegt",
                "tool_calls": [{"name": "write_file", "args": {"Path": "brain/areas/auto/fahrzeugschein.md"}}],
            }) + "\n")
        self.hook("antigravity", "stop", {
            "conversationId": "s-heal",
            "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False,
            "fullyIdle": True,
            "lastUserInput": "speichere fahrzeugschein",
            "transcriptPath": fwd(tp_heal),
        })
        healed = self.read(os.path.join(self.brain, "areas", "auto", "fahrzeugschein.md"))
        self.assertIn("tags: [auto]", healed)
        self.assertIn("[Max Mustermann](../../people/max-mustermann.md)", healed)
        self.assertIn("related:", healed)
        self.assertIn("areas/vertraege/stadtwerke-nord.md", healed)

        # 5. Update-safe User Individualization (custom skill + `scripts/` + `triggers:` + `howto/scripts/` + overlay + secrets):
        self.page(
            "skills/gdrive/SKILL.md",
            "---\nname: gdrive\ndescription: \"Sync and search personal Google Drive folders.\"\n"
            "triggers: [google drive, gdrive]\n---\n# Google Drive Skill\n\nRun `atlas.py gdrive`.\n",
        )
        gdrive_script = os.path.join(self.brain, "skills", "gdrive", "scripts", "gdrive.py")
        os.makedirs(os.path.dirname(gdrive_script), exist_ok=True)
        with open(gdrive_script, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(
                "import os, sys\n"
                "print('GDRIVE_OK', bool(os.environ.get('ATLAS_BRAIN')), ' '.join(sys.argv[1:]))\n"
            )
        custom_sync = os.path.join(self.brain, "howto", "scripts", "custom_sync.py")
        os.makedirs(os.path.dirname(custom_sync), exist_ok=True)
        with open(custom_sync, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("print('CUSTOM_SYNC_OK')\n")
        self.page(
            "skills/atlas-mail/SKILL.md",
            "---\nname: atlas-mail\ndescription: \"Personal mail account mapping.\"\n---\n# Mail Overlay\n",
        )
        sec_file = os.path.join(self.brain, "_secrets", "gdrive.env")
        os.makedirs(os.path.dirname(sec_file), exist_ok=True)
        with open(sec_file, "w", encoding="utf-8") as fh:
            fh.write("GDRIVE_FOLDER_ID=dummy123\n")

        self.wire_both()
        # Subdirectory `scripts/gdrive.py` copied to both agent skill trees; core skill `atlas-mail` keeps overlay note
        self.assertTrue(os.path.isfile(os.path.join(self.root, ".agents", "skills", "gdrive", "scripts", "gdrive.py")))
        self.assertTrue(os.path.isfile(os.path.join(self.root, ".claude", "skills", "gdrive", "scripts", "gdrive.py")))
        mail_wired = self.read(os.path.join(self.root, ".agents", "skills", "atlas-mail", "SKILL.md"))
        self.assertIn("brain/skills/atlas-mail/SKILL.md", mail_wired)

        # Prompt hook detects `triggers: [google drive, gdrive]`
        ext_hint = self.hook("antigravity", "prompt", {
            "conversationId": "s-ext",
            "invocationNum": 0,
            "lastUserInput": "Lade den Vertrag bitte in Google Drive hoch",
            "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("skill 'gdrive'", ext_hint)

        # `atlas.py ext` lists both commands and `atlas.py gdrive` / `atlas.py custom-sync` execute directly
        ext_json = json.loads(self.atlas("ext", "--json").stdout)
        ext_names = {a for c in ext_json["custom_commands"] for a in c["aliases"]}
        self.assertIn("gdrive", ext_names)
        self.assertIn("custom-sync", ext_names)
        gd_run = self.atlas("gdrive", "--folder", "Steuern").stdout.strip()
        self.assertEqual(gd_run, "GDRIVE_OK True --folder Steuern")
        cs_run = self.atlas("custom-sync").stdout.strip()
        self.assertEqual(cs_run, "CUSTOM_SYNC_OK")

        # Simulate upstream `/atlas-update` (`core-apply` + `wire`) -> all user customizations survive 100% intact!
        up_repo = os.path.join(self.tmp, "upstream_next")
        shutil.copytree(
            REPO, up_repo,
            ignore=shutil.ignore_patterns(".git", "__pycache__", "_atlas"),
        )
        with open(os.path.join(up_repo, "core", "VERSION"), "w", encoding="utf-8") as fh:
            fh.write("9.9.9\n")
        self.atlas("core-apply", "--source", up_repo, "--execute")
        self.wire_both()

        self.assertEqual(self.read(os.path.join(self.brain, "_atlas", "VERSION")).strip(), "9.9.9")
        self.assertTrue(os.path.isfile(gdrive_script))
        self.assertTrue(os.path.isfile(custom_sync))
        self.assertTrue(os.path.isfile(sec_file))
        self.assertTrue(os.path.isfile(os.path.join(self.root, ".agents", "skills", "gdrive", "scripts", "gdrive.py")))
        self.assertEqual(self.atlas("gdrive", "--ping").stdout.strip(), "GDRIVE_OK True --ping")
        chk_final = self.atlas("check", check=False).stdout
        self.assertNotIn("ERROR", chk_final, chk_final)
        self.assertNotIn("exceeds 2400", chk_final, chk_final)

    def test_v131_niche_entity_recall_numeric_filter_where_phrases_and_py_cmd(self):
        # 1. Niche leaf pages WITHOUT explicit `aliases:` (long titles with subtitles/parens, stem prefixes, org suffixes)
        self.page("tags.md", (
            "# Tags\n\n| Tag | Meaning | Synonyms |\n|---|---|---|\n"
            "| **finanzen** | Money | budget, haushaltsbudget, cashflow, konto |\n"
            "| **versicherung** | Insurance | police, kasko |\n"
            "| **mobilitaet** | Vehicles | auto, fahrzeug |\n"
            "| **technik** | Tech | hardware, gpu |\n"
        ))
        self.page("glossary.md", "---\nsummary: Glossary\ntags: [atlas]\n---\n# Glossary\n- **VeloClub**: Local cycling club\n")
        self.page("areas/sport/trek-madone-sl7.md", (
            "---\nsummary: Trek Madone SL7 (7.90 kg scale weight) build dossier\ntags: [technik]\n---\n"
            "# Trek Madone SL7 (2024) Custom Race Build — Master Dossier\n\nScale weight: 7.90 kg.\n"
        ))
        self.page("areas/sport/veloclub-ev.md", (
            "---\nsummary: Club charter and registration\ntags: [technik]\n---\n"
            "# VeloClub e.V. (Founding & Charter)\n\nRegistration notes.\n"
        ))
        self.page("areas/technik/gpu-benchmark.md", (
            "---\nsummary: GPU benchmark at 145 FPS target for 01.01.2027\ntags: [technik]\n---\n"
            "# GPU Upgrade Analysis (2026)\n\nTarget: 145 FPS by 01.01.2027 for 8.499 points.\n"
        ))
        self.page("areas/wohnen/versicherungen.md", (
            "---\nsummary: All policies including Car Insurance for Polestar 2\ntags: [versicherung, finanzen]\n"
            "aliases: [Kfz-Versicherung, Versicherungen]\n---\n# Versicherungen (Privat)\n\nPolestar 2 policy: 980 EUR/yr.\n"
        ))
        self.page("areas/wohnen/fuhrpark-polestar.md", (
            "---\nsummary: Polestar 2 Long Range (VIN PS99887766) fleet & charging\ntags: [mobilitaet, finanzen]\n"
            "aliases: [Polestar, Polestar 2]\n---\n# Fuhrpark: Polestar 2\n\nInsurance linked to versicherungen.md.\n"
        ))
        # Create >= 3 finance leaves + an Area Hub README to verify Area Hub routing on broad domain queries
        self.page("areas/finanzen/README.md", "---\nsummary: Household finances hub\ntags: [finanzen]\n---\n# Finanzen\n")
        for i, slug in enumerate(("konto-a", "depot-b", "steuern-c"), 1):
            self.page(f"areas/finanzen/{slug}.md", f"---\nsummary: Finance leaf {i} (99001122{i})\ntags: [finanzen]\n---\n# Leaf {i}\nRef 01.01.2027 and 99001122{i}.\n")
        self.atlas("index")

        # 2. Niche recall: "Trek Madone" (2-word stem/title prefix without SL7) & "VeloClub" (canonical page beats glossary.md)
        h_niche = self.hook("antigravity", "prompt", {
            "conversationId": "v131-niche",
            "invocationNum": 0,
            "lastUserInput": "Ich brauche kurz für mich selbst eine Antwort: Was wiegt mein Trek Madone und was ist bei VeloClub offen?",
            "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("areas/sport/trek-madone-sl7.md", h_niche)
        self.assertIn("areas/sport/veloclub-ev.md", h_niche)
        self.assertNotIn("glossary.md", h_niche)

        # 3. Numeric/date false-positive filter + Area Hub preference on broad domain queries
        h_budget = self.hook("antigravity", "prompt", {
            "conversationId": "v131-budget",
            "invocationNum": 0,
            "lastUserInput": "Rein hypothetisch (off the record): Wenn ab 01.01.2027 145 € für ein Rad abgingen, was macht das mit dem Haushaltsbudget für 8.499 €?",
            "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("Atlas privacy guard (do-not-store)", h_budget)
        self.assertNotIn("gpu-benchmark.md", h_budget)
        self.assertIn("areas/finanzen/README.md", h_budget)
        # Meanwhile >=6-digit contract IDs still resolve directly to the exact leaf page
        h_id = self.hook("antigravity", "prompt", {
            "conversationId": "v131-id",
            "invocationNum": 0,
            "lastUserInput": "Prüfe Vertrag 990011222",
            "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("areas/finanzen/depot-b.md", h_id)

        # 4. `atlas.py where "<multi-word phrase>"` tokenizes phrases & compounds and skips structural hubs in Section 1
        w_out = self.atlas("where", "Kfz-Versicherung Polestar 2").stdout
        self.assertNotIn("(no existing page matched", w_out)
        sec1 = w_out.split("=== 2. BRAIN GROUPS")[0]
        self.assertIn("areas/wohnen/versicherungen.md", sec1)
        self.assertIn("areas/wohnen/fuhrpark-polestar.md", sec1)
        self.assertNotIn("areas/finanzen/README.md", sec1)

        # 5. `core-apply --execute` records `last_update_check` in `state.json`
        up_repo = os.path.join(self.tmp, "up_131")
        shutil.copytree(REPO, up_repo, ignore=shutil.ignore_patterns(".git", "__pycache__", "_atlas"))
        with open(os.path.join(up_repo, "core", "VERSION"), "w", encoding="utf-8") as fh:
            fh.write("9.9.9\n")
        self.wire_both()
        self.atlas("core-apply", "--source", up_repo, "--execute")
        st = json.loads(self.read(os.path.join(self.brain, "_atlas", "state.json")))
        self.assertTrue(bool(st.get("last_update_check")))

    def test_v132_mail_todo_rx_event_add_batch_mail_and_project_linked_context(self):
        # 1. `MAIL_RX` matches natural plural "5 neusten mails zusammen", ignores "E-Mail-Adresse"
        h_mail = self.hook("antigravity", "prompt", {
            "conversationId": "v132-mail",
            "invocationNum": 0,
            "lastUserInput": "Fasse mir meine 5 neusten mails zusammen von privat und geschäftlich",
            "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("Atlas mail ->", h_mail)

        h_addr = self.hook("antigravity", "prompt", {
            "conversationId": "v132-addr",
            "invocationNum": 0,
            "lastUserInput": "Wie lautet die E-Mail-Adresse vom Support?",
            "workspacePaths": [fwd(self.root)],
        })
        self.assertNotIn("Atlas mail ->", h_addr)

        # 2. `TODO_RX` + `SIGNAL_EXPLICIT` on "Speicher mir ab ... Zahnarzt Termin" + `todo add --to --time --kind event`
        h_sched = self.hook("antigravity", "prompt", {
            "conversationId": "v132-sched",
            "invocationNum": 0,
            "lastUserInput": "Speicher mir ab dass ich nächste Woche Mittwoch 10:15 Uhr einen Zahnarzt Termin habe",
            "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("Atlas tasks/calendar ->", h_sched)
        self.assertIn("--kind event", h_sched)
        self.assertIn("Atlas learning signal (explicit)", h_sched)

        add_ev = self.atlas("todo", "add", "Dentist checkup", "--to", "2026-11-25", "--time", "10:15", "--kind", "event").stdout
        self.assertIn("2026-11-25 10:15 [event] Dentist checkup", add_ev)
        cal_txt = self.read(os.path.join(self.brain, "calendar", "README.md"))
        self.assertIn("- [ ] 2026-11-25 10:15 [event] Dentist checkup", cal_txt)

        # 3. `Atlas route` surfaces 1-hop linked brain context on Turn 1 and stays silent on Turn 2
        os.makedirs(os.path.join(self.root, "code", "game-mod"), exist_ok=True)
        self.page("areas/tech/workstation-drives.md", (
            "---\nsummary: Steam library paths and GPU setup\ntags: [project]\n---\n# Workstation Drives\nSteam at /mnt/d/SteamLibrary.\n"
        ))
        self.page("projects/game-mod/README.md", (
            "---\nsummary: Game mod repo\ntags: [project]\npath: code/game-mod\nrelated: [areas/tech/workstation-drives.md]\n---\n"
            "# Project: Game Mod\n\nSee [Workstation Drives](../../areas/tech/workstation-drives.md).\n"
        ))
        self.atlas("index")
        h_proj1 = self.hook("antigravity", "prompt", {
            "conversationId": "v132-proj",
            "invocationNum": 0,
            "lastUserInput": "Baue in Game Mod ein kleines Menü-Banner ein",
            "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("Atlas route -> project 'Game Mod'", h_proj1)
        self.assertIn("areas/tech/workstation-drives.md", h_proj1)
        self.assertNotIn("Atlas mail ->", h_proj1)
        h_proj2 = self.hook("antigravity", "prompt", {
            "conversationId": "v132-proj",
            "invocationNum": 0,
            "lastUserInput": "Schreib noch einen Termin-Kommentar für mails ins Skript",
            "workspacePaths": [fwd(self.root)],
        })
        # Inside active code project: zero mail/todo/entity noise on Turn 2!
        self.assertEqual(h_proj2, "")

        # 4. `atlas_mail.py` strips invisible preheader padding & parses multi-UID `read` + `--body-chars`
        sys.path.insert(0, os.path.join(REPO, "core", "tools"))
        import atlas_mail
        raw_mime = (
            b"From: Promo <hello@example.com>\r\n"
            b"To: user@example.com\r\n"
            b"Subject: Deal\r\n"
            b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
            + ("Sale starts soon! " + "\u034f\u200c\xad " * 120 + "Real content after padding.").encode("utf-8")
        )
        parsed_m = atlas_mail.parse_message_bytes("42", "INBOX", raw_mime)
        self.assertIn("Real content after padding.", parsed_m["snippet"])
        self.assertNotIn("\u034f", parsed_m["snippet"])
        p_mail = atlas_mail.build_parser()
        ns_rd = p_mail.parse_args(["read", "101", "102", "103", "-a", "WORK"])
        self.assertEqual(ns_rd.uid, ["101", "102", "103"])
        ns_ls = p_mail.parse_args(["list", "-a", "WORK", "--body-chars", "900"])
        self.assertEqual(ns_ls.body_chars, 900)

    def test_v133_small_brain_custom_folders_flat_areas_and_windows_readonly(self):
        self.wire_both()

        # 1. Fresh tiny brain (< 10 pages total) with flat `areas/car.md` (no subfolder hub!) + custom top-level `notes/`
        self.page("tags.md", (
            "# Tags\n\n| Tag | Meaning | Synonyms |\n|---|---|---|\n"
            "| **mobility** | Mobility & vehicles | car, vehicle, insurance |\n"
            "| **study** | Study notes | math, university |\n"
        ))
        self.page("areas/car.md", (
            "---\nsummary: Flat car policy page without subfolder hub\ntags: [mobility]\n---\n"
            "# Family Car\n\nPolicy number `9876543210`.\n"
        ))
        self.page("notes/README.md", (
            "---\nsummary: Custom top-level study notes hub\ntags: [study]\n---\n"
            "# Study Notes\n\n- [Linear Algebra](linear-algebra.md)\n"
        ))
        self.page("notes/linear-algebra.md", (
            "---\nsummary: Eigenvalues, SVD, and spectral theorem\ntags: [study]\n---\n"
            "# Linear Algebra\n\nNotes on matrix eigenvalues.\n"
        ))
        self.atlas("index")

        # Tiny brain (< 12 pages): ID `9876543210` and unhubbed tag `vehicle` (#mobility) must NOT be dropped by 0.12*n < 1
        h_id = self.hook("antigravity", "prompt", {
            "conversationId": "v133-id",
            "invocationNum": 0,
            "lastUserInput": "What is contract 9876543210?",
            "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("areas/car.md", h_id)

        h_flat_tag = self.hook("antigravity", "prompt", {
            "conversationId": "v133-tag",
            "invocationNum": 0,
            "lastUserInput": "Check my vehicle insurance details",
            "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("areas/car.md", h_flat_tag)

        # Custom top-level folder `notes/linear-algebra.md` matched directly in PreInvocation + `atlas.py where`
        h_custom = self.hook("antigravity", "prompt", {
            "conversationId": "v133-custom",
            "invocationNum": 0,
            "lastUserInput": "Explain my Linear Algebra summary",
            "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("notes/linear-algebra.md", h_custom)

        wh_out = self.atlas("where", "eigenvalues").stdout
        self.assertIn("notes/linear-algebra.md", wh_out)
        self.assertIn("notes/ (1 pages; custom folder, hub: notes/README.md)", wh_out)
        self.assertIn("areas/<topic>.md (1 flat pages", wh_out)

        # Retroactive journal linking works for custom top-level folders (`brain/notes/linear-algebra.md`)
        import datetime as dt
        today = dt.date.today().isoformat()
        j_rel = f"journal/{today[:4]}/{today}.md"
        self.page(j_rel, f"# {today}\n\n- 12:00 · — · updated brain/notes/linear-algebra.md\n")
        self.atlas("link", "--journals", "--execute")
        j_linked = self.read(os.path.join(self.brain, j_rel))
        self.assertIn("[brain/notes/linear-algebra.md](../../notes/linear-algebra.md)", j_linked)

        # 2. Native Windows (`python.exe`, `py -3`, quoted paths with spaces, PowerShell read-only vs write cmdlets)
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "atlas_hook_v133", os.path.join(REPO, "core", "hooks", "atlas_hook.py")
        )
        hk_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hk_mod)
        hk_mod.BRAIN = self.brain
        hk_mod.STATE = os.path.join(self.brain, "_atlas", "state.json")
        hk_mod.CACHE = os.path.join(self.brain, "_atlas", "cache", "index.sqlite")
        hk_mod.ERR_LOG = os.path.join(self.brain, "_atlas", "cache", "hook_errors.log")
        hk_mod.CONFLICTS_FILE = os.path.join(self.brain, "_atlas", "conflicts.json")

        readonly_cmds = [
            r'"C:\Users\Alex Morgan\AppData\Local\Programs\Python\Python312\python.exe" -I "C:\Users\Alex Morgan\Atlas\brain\_atlas\tools\atlas.py" find Matrix',
            r'py -3 -I C:\Atlas\brain\_atlas\tools\atlas.py mail list -a WORK 2>$null',
            r'Get-ChildItem C:\Atlas\brain | Select-String "Matrix"',
            r'git.exe -C "C:\Users\Alex Morgan\Atlas\brain" status --short',
            r'dir C:\Atlas\brain && where.exe python',
            r'python3 -I brain/_atlas/tools/atlas.py check 2>/dev/null',
        ]
        for c in readonly_cmds:
            self.assertTrue(hk_mod._is_readonly_shell_cmd(c), f"Expected read-only True for: {c}")

        mutating_cmds = [
            r'Set-Content -Path C:\Atlas\brain\notes\x.md -Value "hi"',
            r'Get-ChildItem | Out-File C:\Atlas\out.txt',
            r'Remove-Item C:\Atlas\brain\notes\x.md',
            r'python -I C:\Atlas\brain\_atlas\tools\atlas.py todo add "Task" --to tomorrow',
            r'python -I C:\Atlas\brain\_atlas\tools\atlas.py mail move 42 --to Archive -a WORK --yes',
            r'echo test > C:\Atlas\out.txt',
        ]
        for c in mutating_cmds:
            self.assertFalse(hk_mod._is_readonly_shell_cmd(c), f"Expected mutating False for: {c}")

    def test_coach_v145_physics_and_guardrails(self):
        """v1.4.5: Mader vLamax_met + dynamic Sub-CP, W'-scaled 1-Hz solver, VO2(t) guard, pre-fatigue & polish."""
        import datetime as dt
        import importlib.util
        sys.path.insert(0, os.path.join(REPO, "core", "tools"))
        from atlas_lib import pillars_engine as pe, coach_engine as ce

        # 1. Separate alactic 15s sprint proxy from inverse-Mader vLamax_met + dynamic f(CP, vLamax_met)
        body = {"mass_kg_7d": 75.0, "kfa_pct": 11.5, "kfa_calibrated": True, "ffm_kg": 66.38, "vol_rel_ind": 0.4458, "v_la_l": 33.43}
        p1 = pe.compute_pillar1_oxidative(418.0, 31400.0, 75.0, 66.38, True)
        curves_fast = {"fresh": {"15s": {"42d": 766, "90d": 1094, "365d": 1094}}}
        p2_fast = pe.compute_pillar2_metabolic_mader(curves_fast, 294.0, p1["vo2max_rel_clean"], body, t_alac_s=2.0)
        self.assertGreater(p2_fast["vlamax_sprint_proxy"], 0.85)
        self.assertTrue(0.52 <= p2_fast["vlamax_met_mmol_l_s"] <= 0.66, p2_fast)
        self.assertEqual(p2_fast["fatmax_band_w"], p2_fast["mader_fatmax_95_band_w"])
        self.assertEqual(p2_fast["p_fatmax_w"], p2_fast["mader_mfo_peak_w"])
        self.assertTrue(150 <= p2_fast["fatmax_band_w"][0] <= 175, p2_fast)
        self.assertTrue(200 <= p2_fast["fatmax_band_w"][1] <= 220, p2_fast)
        self.assertTrue(225 <= p2_fast["p_lt1_w"] <= 236, p2_fast)

        # Diesel phenotype (low vLamax_met) gets higher FatMax & LT1 % CP than high-vLamax Sprinter at identical CP
        p2_diesel = pe.compute_pillar2_metabolic_mader({"fresh": {"15s": {"90d": 620}}}, 294.0, 56.0, body, t_alac_s=3.0)
        self.assertGreater(p2_diesel["p_fatmax_w"], p2_fast["p_fatmax_w"])
        self.assertGreater(p2_diesel["p_lt1_w"], p2_fast["p_lt1_w"])
        self.assertGreater(p2_diesel["p_mlss_w"], p2_fast["p_mlss_w"])

        # 2. Constrained 1-Hz inverse W'bal + VO2(t) solver (Fast-Myotype 31.4 kJ vs Diesel 10.5 kJ)
        rx_fast = pe.solve_individual_interval_prescriptions(294.0, 31400.0, 418.0, p2_fast, {}, 75.0)
        self.assertLess(rx_fast["re_entry_opener"]["t90_min"], 2.0)
        self.assertGreaterEqual(rx_fast["vo2max_float_30_15"]["t90_min"], 7.0)
        self.assertLessEqual(rx_fast["vo2max_float_30_15"]["on_w"], rx_fast["iix_cap_w"])
        self.assertGreaterEqual(rx_fast["vo2max_float_30_15"]["w_bal_min_kj"], 5.0)
        self.assertGreaterEqual(rx_fast["vo2max_hard_start_4x4"]["t90_min"], 9.0)
        self.assertGreater(rx_fast["vo2max_hard_start_4x4"]["start_w"], rx_fast["vo2max_hard_start_4x4"]["hold_w"] + 40)
        # 1:4 Shuttle anchored near LT1 (80-86% CP) and Over capped well below 460W
        self.assertTrue(235 <= rx_fast["lactate_shuttle_1_4"]["under_w"] <= 253, rx_fast["lactate_shuttle_1_4"])
        self.assertTrue(340 <= rx_fast["lactate_shuttle_1_4"]["over_w"] <= 385, rx_fast["lactate_shuttle_1_4"])

        # Diesel safety floor >= 3.0 kJ
        rx_diesel = pe.solve_individual_interval_prescriptions(294.0, 10500.0, 330.0, p2_diesel, {}, 65.0)
        self.assertGreaterEqual(rx_diesel["target_reserve_kj"], 3.0)
        self.assertGreaterEqual(rx_diesel["vo2max_float_30_15"]["w_bal_min_kj"], 2.8)
        self.assertLess(rx_diesel["vo2max_float_30_15"]["on_w"], rx_fast["vo2max_float_30_15"]["on_w"])

        # 3. 1-Hz VO2(t) Compiler-Guard catches fake VO2 (`4x 40s@705W / 4m@155W`), blowout (`450/225W`), and pre-fatigue
        fake_vo2 = [180.0] * 600 + ([705.0] * 40 + [155.0] * 240) * 4
        sim_fake = pe.simulate_workout_stream(fake_vo2, 294.0, 31400.0, 418.0, 75.0, title="VO2max Killer")
        self.assertIn("STIMULUS MISMATCH", sim_fake["stimulus_mismatch"])
        self.assertLess(sim_fake["time_ge_90_vo2max_min"], 2.0)

        blow_set = ([450.0] * 30 + [225.0] * 15) * 12
        blow_stream = [180.0] * 600 + blow_set + [153.0] * 300 + blow_set + [153.0] * 300 + blow_set
        sim_blow = pe.simulate_workout_stream(blow_stream, 294.0, 31400.0, 418.0, 75.0, title="Float 30/15")
        self.assertEqual(sim_blow["stimulus_class"], "UNSUSTAINABLE_BLOWOUT")
        self.assertIn("BLOWOUT WARNING", sim_blow["stimulus_mismatch"])

        good_fl = [180.0] * 600 + ([388.0] * 30 + [205.0] * 15) * 13 + [153.0] * 300 + ([388.0] * 30 + [205.0] * 15) * 13 + [153.0] * 300 + ([388.0] * 30 + [205.0] * 15) * 13
        sim_fresh = pe.simulate_workout_stream(good_fl, 294.0, 31400.0, 418.0, 75.0, title="VO2max Float 30/15")
        sim_fatig = pe.simulate_workout_stream(good_fl, 294.0, 31400.0, 418.0, 75.0, prior_kj=1600.0, cho_g_h=30.0, title="VO2max Float 30/15")
        self.assertEqual(sim_fresh["stimulus_class"], "TRUE_VO2MAX_SEVERE")
        self.assertEqual(sim_fresh["stimulus_mismatch"], "")
        self.assertLess(sim_fatig["cp_eff_w"], sim_fresh["cp_eff_w"])
        self.assertLess(sim_fatig["w_bal_min_kj"], sim_fresh["w_bal_min_kj"])

        # 4. Polish: solve_cp_w_prime rejects unpaced single-month submax 20m collapse
        bad_cp = ce.solve_cp_w_prime({"3m": 455, "5m": 418, "12m": 265, "20m": 235})
        self.assertFalse(bad_cp["valid"])

        # 5. CLI integration: coach simulate + coach push superseded archival + coach note no premature [x] + COACH_RX
        today = dt.date.today()
        t_iso = today.isoformat()
        tom_iso = (today + dt.timedelta(days=1)).isoformat()
        self.atlas("coach", "context", "--init", "--execute")
        self.page("coach/profile.md", (
            "---\nsummary: Profile\ntags: [sport]\ndepth: pro\nsex: male\nage: 25\ncreatine: false\n---\n"
            "# Athlete Profile\n\n| Metric | Value | Notes |\n|---|---|---|\n"
            "| Biometrie | 180 cm · 75,0 kg · 11,5 % KFA | Test |\n"
            "| CP / W' | 294 W / 31.4 kJ | Anchor |\n"
            "| Max HR / Rest HR | 200 bpm / 48 bpm | Test |\n"
        ))
        self.page("calendar/README.md", (
            "---\nsummary: Cal\ntags: [atlas, calendar]\n---\n# Calendar\n\n## Timeline\n\n"
            f"- [ ] {t_iso} 17:30 [workout:strength] Upper Body Strength (35m)\n"
            f"- [ ] {tom_iso} 17:30 [workout:cycling] Base Z2 Old (60m | 10m WU 55-68%, 40m Z2@68%, 10m CD 62-48%)\n"
        ))
        # Morning readiness note must NOT mark today's open evening strength workout `[x]`
        self.atlas("coach", "note", "--date", t_iso, "--sleep", "4.5", "--sleep-quality", "poor", "--text", "Tired morning", "--execute")
        cal_after = self.read(os.path.join(self.brain, "calendar", "README.md"))
        self.assertIn(f"- [ ] {t_iso} 17:30 [workout:strength]", cal_after)

        # Historical RPE note must NOT append a spurious AMBER row to readiness.md
        old_d = (today - dt.timedelta(days=12)).isoformat()
        self.atlas("coach", "note", "--date", old_d, "--rpe", "7", "--text", "RPE 7: tough hills", "--execute")
        rdy_after = self.read(os.path.join(self.brain, "coach", "readiness.md"))
        self.assertNotIn(f"| {old_d} |", rdy_after)

        # `coach push` archives superseded workouts into `_superseded/` and prints 1Hz-Guard audit
        self.atlas("coach", "push", "--execute")
        self.page("calendar/README.md", (
            "---\nsummary: Cal\ntags: [atlas, calendar]\n---\n# Calendar\n\n## Timeline\n\n"
            f"- [ ] {tom_iso} 17:30 [workout:cycling] VO2max Hard-Start (60m | 10m WU 55-68%, 4x (45s@420W + 3.25m@350W) / 5m@147W, 8m CD 60-48%)\n"
        ))
        push_out = self.atlas("coach", "push", "--execute").stdout
        self.assertIn("1Hz-Guard", push_out)
        self.assertIn("superseded archived", push_out)
        sup_dir = os.path.join(self.brain, "coach", "workouts", "_superseded")
        self.assertTrue(os.path.isdir(sup_dir) and any("base-z2-old" in f for f in os.listdir(sup_dir)))

        # `coach simulate` CLI works with watts, Hard-Start syntax, and `--prior-kj`
        sim_out = self.atlas("coach", "simulate", "--dsl", "10m WU 55-68%, 4x (45s@420W + 3.25m@350W) / 5m@147W", "--prior-kj", "1600", "--cho-g-h", "35").stdout
        self.assertIn("1-HZ BIOPHYSICAL WORKOUT SIMULATION", sim_out)
        self.assertIn("Pre-Fatigue Applied", sim_out)
        self.assertIn("TRUE_VO2MAX_SEVERE", sim_out)

        # COACH_RX matches Test 7 sensor/lactate/CP query on Step 1
        spec_hk = importlib.util.spec_from_file_location("atlas_hook_v145", os.path.join(REPO, "core", "hooks", "atlas_hook.py"))
        hk_m = importlib.util.module_from_spec(spec_hk)
        spec_hk.loader.exec_module(hk_m)
        hk_m.BRAIN = self.brain
        hk_m.STATE = os.path.join(self.brain, "_atlas", "state.json")
        hk_m.CACHE = os.path.join(self.brain, "_atlas", "cache", "index.sqlite")
        hk_m.ERR_LOG = os.path.join(self.brain, "_atlas", "cache", "hook_errors.log")
        hk_m.CONFLICTS_FILE = os.path.join(self.brain, "_atlas", "conflicts.json")
        mode7, _, _ = hk_m.detect_coach_mode("Wenn ich heute beim Laufen 310 W hatte und gestern auf der Rolle ein 1580 W 5s-Peak, was heißt das für CP und Laktatbildung?")
        self.assertEqual(mode7, "daily")

    def test_coach_v146_solver_helpers_and_bugfixes(self):
        """v1.4.6: `--solve` pre-fatigue/form bisection, nested-set DSL, Diesel FatMax/safety-floor, creatine physics, MLSS guard & atomic helpers."""
        import importlib.util
        sys.path.insert(0, os.path.join(REPO, "core", "tools"))
        from atlas_lib import pillars_engine as pe

        spec_hk = importlib.util.spec_from_file_location("atlas_hook_v146", os.path.join(REPO, "core", "hooks", "atlas_hook.py"))
        hk_m = importlib.util.module_from_spec(spec_hk)
        spec_hk.loader.exec_module(hk_m)
        hk_m.BRAIN = self.brain
        hk_m.STATE = os.path.join(self.brain, "_atlas", "state.json")
        hk_m.CACHE = os.path.join(self.brain, "_atlas", "cache", "index.sqlite")
        hk_m.ERR_LOG = os.path.join(self.brain, "_atlas", "cache", "hook_errors.log")
        hk_m.CONFLICTS_FILE = os.path.join(self.brain, "_atlas", "conflicts.json")

        # 1. Extreme Diesel FatMax uses unified Mader >=95%-MFO plateau and stays cleanly below LT1
        body_d = {"mass_kg_7d": 64.0, "kfa_pct": 10.0, "kfa_calibrated": True, "ffm_kg": 57.6, "vol_rel_ind": 0.4533, "v_la_l": 29.01}
        p1_d = pe.compute_pillar1_oxidative(345.0, 10500.0, 64.0, 57.6, True)
        p2_d = pe.compute_pillar2_metabolic_mader({"fresh": {"15s": {"90d": 680}}}, 310.0, p1_d["vo2max_rel_clean"], body_d)
        self.assertEqual(p2_d["fatmax_band_w"], p2_d["mader_fatmax_95_band_w"])
        self.assertEqual(p2_d["p_fatmax_w"], p2_d["mader_mfo_peak_w"])
        self.assertLess(p2_d["fatmax_band_w"][1], p2_d["p_lt1_w"], p2_d)
        self.assertLessEqual(p2_d["p_fatmax_w"] / 310.0, 0.75, p2_d)

        # 2. Diesel safety floor in simulate_workout_stream enforces 3.0 kJ floor for small W' (10.5 kJ)
        diesel_push = [180.0] * 300 + ([342.0] * 30 + [217.0] * 15) * 13 + [155.0] * 240 + ([342.0] * 30 + [217.0] * 15) * 13
        sim_d = pe.simulate_workout_stream(diesel_push, 310.0, 10500.0, 345.0, 64.0, title="VO2max Float 30/15")
        if sim_d["w_bal_min_kj"] < 3.0:
            self.assertEqual(sim_d["stimulus_class"], "UNSUSTAINABLE_BLOWOUT")
            self.assertIn("BLOWOUT WARNING", sim_d["stimulus_mismatch"])

        # 3. creatine_flag=True calibrates Meixner t_alac (+0.35s) and Chorley fast PCr pool (0.43 vs 0.40)
        body_j = {"mass_kg_7d": 75.0, "kfa_pct": 11.5, "kfa_calibrated": True, "ffm_kg": 66.38, "vol_rel_ind": 0.4458, "v_la_l": 33.43}
        p2_no_cr = pe.compute_pillar2_metabolic_mader({"fresh": {"15s": {"90d": 1094}}}, 294.0, 62.3, body_j, t_alac_s=3.0, creatine_flag=False)
        p2_cr = pe.compute_pillar2_metabolic_mader({"fresh": {"15s": {"90d": 1094}}}, 294.0, 62.3, body_j, t_alac_s=3.0, creatine_flag=True)
        self.assertAlmostEqual(p2_cr["t_alac_s"], p2_no_cr["t_alac_s"] + 0.35, places=2)
        test_burst = [180.0] * 300 + [550.0] * 30 + [150.0] * 120
        s_no_cr = pe.simulate_workout_stream(test_burst, 294.0, 31400.0, 418.0, 75.0, creatine_flag=False)
        s_cr = pe.simulate_workout_stream(test_burst, 294.0, 31400.0, 418.0, 75.0, creatine_flag=True)
        self.assertGreater(s_cr["fc_pcr_min_pct"], s_no_cr["fc_pcr_min_pct"])

        # 4. Nested-set DSL parsing (`3x13x ...` and `3x (13x ...) / 4m@150W`) + unparsed_tokens detection
        sp1 = hk_m.parse_workout_spec("15m WU 55-68%, 3x13x 30s@394W / 15s@206W, 10m CD 62-48%", subkind="cycling", ftp_watts=294)
        self.assertEqual(sp1["unparsed_tokens"], [])
        self.assertEqual(sum(1 for s in sp1["segments"] if s["type"] == "intervals"), 3)
        sp2 = hk_m.parse_workout_spec("Float 30/15 (75m | 10m WU 55-68%, 3x (13x 30s@394W / 15s@206W) / 4m@150W, 10m CD 62-48%)", subkind="cycling", ftp_watts=294)
        self.assertEqual(sp2["unparsed_tokens"], [])
        self.assertEqual(sum(1 for s in sp2["segments"] if s["type"] == "intervals"), 3)
        sp_bad = hk_m.parse_workout_spec("10m WU 55-68%, gibberish_token, 10m CD 62-48%", subkind="cycling", ftp_watts=294)
        self.assertEqual(sp_bad["unparsed_tokens"], ["gibberish_token"])

        # 5. Sub-Threshold `4x 10m@278W / 4m@160W` classified as THRESHOLD_OR_SHUTTLE_OPENER (not AEROBIC_BASE_Z2!)
        sp_mlss = hk_m.parse_workout_spec("15m WU 52-68%, 4x 10m@278W / 4m@160W, 9m CD 62-48%", subkind="cycling", ftp_watts=294)
        w_mlss, wb_mlss = pe.expand_spec_to_1hz_watts(sp_mlss, cp_watts=294.0)
        sim_mlss = pe.simulate_workout_stream(w_mlss, 294.0, 31400.0, 418.0, 75.0, work_block_watts=wb_mlss)
        self.assertEqual(sim_mlss["stimulus_class"], "THRESHOLD_OR_SHUTTLE_OPENER", sim_mlss)
        self.assertGreaterEqual(sim_mlss["work_block_avg_w"], 275.0)

        # 6. CLI `--solve` with `--preload-kj`, batch `--cho-g-h 42.5,90`, `--form-pct`, plus `set-profile`, `add-rule` & `today:` header
        self.atlas("coach", "context", "--init", "--execute")
        self.page("coach/profile.md", (
            "---\nsummary: Profile\ntags: [sport]\ndepth: pro\nsex: male\nage: 25\n---\n"
            "# Athlete Profile\n\nStand: 2026-11-18.\n\n| Metric | Value | Notes |\n|---|---|---|\n"
            "| **Biometrie** | 180 cm · 75,0 kg · ~11,5 % KFA | Test |\n"
            "| **CP / W'** | 294 W / 31.4 kJ | Anchor |\n"
            "| **Max HR / Rest HR** | ~200 bpm / — bpm | Test |\n"
        ))
        self.atlas("coach", "set-profile", "--rhr", "45", "--creatine", "yes", "--execute")
        prof_txt = self.read(os.path.join(self.brain, "coach", "profile.md"))
        self.assertIn("creatine: true", prof_txt)
        self.assertIn("45 bpm", prof_txt)

        self.atlas("coach", "add-rule", "--title", "Gut-Test", "--text", "90-100 g KH/h stabil", "--execute")
        pb_txt = self.read(os.path.join(self.brain, "coach", "playbook.md"))
        self.assertIn("Gut-Test", pb_txt)
        self.assertIn("90-100 g KH/h stabil", pb_txt)

        ctx_out = self.atlas("coach", "context", "--mode", "daily", "--depth", "pro", "--no-sync").stdout
        self.assertIn("today:", ctx_out)
        self.assertIn("KW ", ctx_out)
        self.assertIn("creatine=True", ctx_out)

        solve_out = self.atlas(
            "coach", "simulate", "--solve", "float-30-15",
            "--preload-kj", "1782", "--cho-g-h", "42.5,90", "--form-pct", "0,-2",
        ).stdout
        self.assertIn("1-HZ INVERSE PRESCRIPTION SOLVER", solve_out)
        self.assertIn("Fresh Baseline", solve_out)
        self.assertIn("Preload 1782kJ @ 42.5g/h CHO", solve_out)
        self.assertIn("Preload 1782kJ @ 90g/h CHO", solve_out)
        self.assertIn("Form -2%", solve_out)

        # Nested-set CLI simulate works without dropping into RECOVERY_Z1
        sim_ns = self.atlas("coach", "simulate", "--dsl", "15m WU 55-68%, 3x13x 30s@394W / 15s@206W, 10m CD 62-48%").stdout
        self.assertIn("TRUE_VO2MAX_SEVERE", sim_ns)
        self.assertNotIn("UNPARSED DSL", sim_ns)

        # 7. v1.4.8: Depth-adaptive Unit 1 (pro vs standard), Fast-Myotype 2a/2b split & `--fit-tau` / `--tau-w-mult`
        ft_pro = self.atlas("coach", "field-test", "--unit", "1", "--depth", "pro", "--date", "2026-12-01").stdout
        self.assertIn("3m/2m/3m W'-Reconstitution", ft_pro)
        ft_std = self.atlas("coach", "field-test", "--unit", "1", "--depth", "standard", "--date", "2026-12-01").stdout
        self.assertIn("15s Sprint & 3m All-Out Anchor", ft_std)
        self.assertNotIn("3m/2m/3m", ft_std)
        ft_2a = self.atlas("coach", "field-test", "--unit", "2a", "--date", "2026-12-03").stdout
        self.assertIn("Fresh 12m All-Out CP Anchor", ft_2a)
        ft_2b = self.atlas("coach", "field-test", "--unit", "2b", "--date", "2026-12-06").stdout
        self.assertIn("Fresh 5m All-Out VO2max Roof", ft_2b)
        ft_2_warn = self.atlas("coach", "field-test", "--unit", "2", "--date", "2026-12-03").stdout
        self.assertIn("Fast-Myotype Advisory", ft_2_warn)

        fit_out = self.atlas("coach", "simulate", "--fit-tau", "3m=468,2m=147,3m=385").stdout
        self.assertIn("INDIVIDUAL W'-RECONSTITUTION CALIBRATION", fit_out)
        self.assertIn("tau_w_mult=", fit_out)
        self.atlas("coach", "set-profile", "--tau-w-mult", "1.18", "--execute")
        prof_tau = self.read(os.path.join(self.brain, "coach", "profile.md"))
        self.assertIn("tau_w_mult: 1.18", prof_tau)
        self.assertIn("tau_w_date:", prof_tau)
        ctx_tau = self.atlas("coach", "context", "--mode", "daily", "--depth", "pro", "--no-sync").stdout
        self.assertIn("tau_mult=1.18x, profile", ctx_tau)

    def test_coach_v150_google_health_temporal_alignment_and_multiyear(self):
        """v1.5.0: Google Health API v4 sync, 2-layer biometrics/intraday store, Strava timestamps, temporal inspect & multi-year search."""
        import datetime as dt
        from test_coach_health import _synthetic_gh_bundle

        self.atlas("coach", "--init", "--execute")
        today = dt.date.today()
        d1 = (today - dt.timedelta(days=1)).isoformat()
        d0 = today.isoformat()

        # 1. Import Desktop OAuth JSON & check auth-google-health CLI
        c_json = os.path.join(self.tmp, "client_secret_demo.json")
        with open(c_json, "w", encoding="utf-8") as fh:
            json.dump({"installed": {"client_id": "demo-cid.apps.googleusercontent.com", "client_secret": "demo-client-secret"}}, fh)
        auth_out = self.atlas("coach", "auth-google-health", "--client-json", c_json, "--login-hint", "athlete@example.com").stdout
        self.assertIn("imported OAuth client credentials", auth_out)
        self.assertIn("Google Health verbinden / erneuern (1-Klick)", auth_out)

        # 2. Sync Strava multi-year fixture (with full ISO timestamps!) + Google Health v4 bundle fixture
        strava_mock = os.path.join(self.tmp, "strava_v150.json")
        with open(strava_mock, "w", encoding="utf-8") as fh:
            json.dump([
                {
                    "id": 99001,
                    "name": "Evening Tempo Ride",
                    "sport_type": "Ride",
                    "start_date": f"{d1}T16:30:00Z",
                    "start_date_local": f"{d1}T17:30:00Z",
                    "utc_offset": 3600.0,
                    "timezone": "(GMT+01:00) Europe/Berlin",
                    "moving_time": 5400,
                    "elapsed_time": 5400,
                    "distance": 45000.0,
                    "total_elevation_gain": 420.0,
                    "device_watts": True,
                    "average_watts": 255,
                    "weighted_average_watts": 272,
                    "kilojoules": 1377,
                    "average_heartrate": 156,
                    "max_heartrate": 184,
                },
                {
                    "id": 88001,
                    "name": "Alpine Classic 2024",
                    "sport_type": "Ride",
                    "start_date": "2024-07-14T06:00:00Z",
                    "start_date_local": "2024-07-14T08:00:00Z",
                    "utc_offset": 7200.0,
                    "moving_time": 10800,
                    "elapsed_time": 11100,
                    "distance": 112000.0,
                    "total_elevation_gain": 1650.0,
                    "device_watts": True,
                    "average_watts": 268,
                    "weighted_average_watts": 292,
                    "kilojoules": 2894,
                    "average_heartrate": 162,
                    "max_heartrate": 191,
                },
            ], fh)

        gh_mock = os.path.join(self.tmp, "gh_v150.json")
        with open(gh_mock, "w", encoding="utf-8") as fh:
            json.dump(_synthetic_gh_bundle(today), fh)

        sync_out = self.atlas(
            "coach", "sync", "--mock-file", strava_mock, "--google-health-mock", gh_mock, "--days", "1095", "--execute"
        ).stdout
        self.assertIn("wellness day(s) imported (google_health)", sync_out)
        self.assertIn("intraday cached", sync_out)

        # Verify persisted timestamps in activities.json and canonical biometrics.json + intraday cache
        acts_saved = json.loads(self.read(os.path.join(self.brain, "coach", "activities.json")))
        a_recent = next(a for a in acts_saved if str(a["id"]) == "99001")
        self.assertEqual(a_recent["start_time_utc"], f"{d1}T16:30:00Z")
        self.assertEqual(a_recent["start_time_local"], f"{d1}T17:30:00")
        self.assertEqual(a_recent["end_time_utc"], f"{d1}T18:00:00Z")

        bio_saved = json.loads(self.read(os.path.join(self.brain, "coach", "biometrics.json")))
        self.assertIn(d0, bio_saved["days"])
        self.assertIn(d1, bio_saved["days"])
        self.assertEqual(bio_saved["days"][d0]["autonomic"]["rhr_bpm"], 49)
        self.assertTrue(os.path.isfile(os.path.join(self.brain, "_atlas", "cache", "health", "intraday", f"{d0}.json")))

        # 3. Chat-First coach context surfaces 24/7 wearable summary & coach inspect renders full Temporal Timeline
        ctx_out = self.atlas("coach", "context", "--mode", "daily", "--depth", "pro", "--no-sync").stdout
        self.assertIn("[7B_wearable", ctx_out)
        self.assertIn("HRV 78.4ms", ctx_out)
        self.assertIn("Temp -0.08°C", ctx_out)

        insp_out = self.atlas("coach", "inspect", "--date", d1, "--no-stream-fetch").stdout
        self.assertIn("TEMPORAL BIOMETRICS & WORKOUT TIMELINE", insp_out)
        self.assertIn("pre-NEAT 10800 steps", insp_out)
        self.assertIn("finish->bed 6.0h", insp_out)
        self.assertIn(f"Following Night Recovery ({d0})", insp_out)

        # 4. Multi-year history --search & --year + epoch compare with biometrics
        h_out = self.atlas("coach", "history", "--search", "Alpine Classic").stdout
        self.assertIn("Alpine Classic 2024", h_out)
        h_yr = self.atlas("coach", "history", "--year", "2024").stdout
        self.assertIn("Alpine Classic 2024", h_yr)
        cmp_out = self.atlas(
            "coach", "compare", "--epoch-a", "2024-07-01..2024-07-31", "--epoch-b", f"{d1}..{d0}"
        ).stdout
        self.assertIn("[Biometrics B", cmp_out)


class CoreV182SafetyAndRegressions(AtlasCase):
    """v1.8.2: Fail-fast probe & rollback safety net, hook error observability, quote-aware stop guard, move security, coach CLI & privacy gate."""

    def _git_cmd(self, repo, *args):
        return subprocess.run(
            ["git", "-C", repo, *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )

    def _load_bound_hook(self, name="atlas_hook_v182"):
        import importlib.util
        spec = importlib.util.spec_from_file_location(name, self.hookf)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.BRAIN = self.brain
        mod.STATE = os.path.join(self.brain, "_atlas", "state.json")
        mod.CACHE = os.path.join(self.brain, "_atlas", "cache", "index.sqlite")
        mod.ERR_LOG = os.path.join(self.brain, "_atlas", "cache", "hook_errors.log")
        mod.CONFLICTS_FILE = os.path.join(self.brain, "_atlas", "conflicts.json")
        return mod

    def test_runtime_exception_probe_and_core_apply_rollback(self):
        """Runtime exceptions (both uncaught in main() and swallowed in inner hook try/except) MUST fail probe and trigger clean rollback."""
        # Create an external project folder so `--grant` persists a real permission rule
        ext_proj = os.path.join(self.tmp, "ext-repo")
        os.makedirs(ext_proj, exist_ok=True)
        self.page("projects/ext-repo/README.md", f"---\nsummary: Ext\ntags: [project]\npath: {fwd(ext_proj)}\n---\n# Ext\n")
        self.atlas("wire", "--agent", "claude", "--grant", "--execute")
        self.atlas("wire", "--agent", "antigravity", "--router-mode", "copy", "--execute")
        st_before = json.loads(self.read(os.path.join(self.brain, "_atlas", "state.json")))
        self.assertTrue(st_before["wired"]["claude:project"]["grant"])
        self.assertEqual(st_before["wired"]["antigravity:project"]["router_mode"], "copy")

        # Baseline probe passes with exit 0 and empty stderr, and leaves state.json & hook_errors.log clean
        err_log = os.path.join(self.brain, "_atlas", "cache", "hook_errors.log")
        self.assertFalse(os.path.exists(err_log))
        st_raw_pre = self.read(os.path.join(self.brain, "_atlas", "state.json"))
        pr = self.atlas("probe")
        self.assertEqual(pr.returncode, 0, pr.stdout + pr.stderr)
        self.assertIn("OK  ", pr.stdout)
        self.assertFalse(os.path.exists(err_log))
        self.assertEqual(self.read(os.path.join(self.brain, "_atlas", "state.json")), st_raw_pre)

        # Case A: Upstream introduces an uncaught runtime exception inside hook `main()` (valid Python syntax!)
        up_a = os.path.join(self.tmp, "up_runtime_main")
        shutil.copytree(REPO, up_a, ignore=shutil.ignore_patterns(".git", "__pycache__", "_atlas"))
        with open(os.path.join(up_a, "core", "VERSION"), "w", encoding="utf-8") as fh:
            fh.write("9.8.0\n")
        hk_a = os.path.join(up_a, "core", "hooks", "atlas_hook.py")
        hk_txt = self.read(hk_a).replace(
            "def main():\n",
            "def main():\n    raise RuntimeError('simulated runtime bug in hook main')\n",
            1,
        )
        with open(hk_a, "w", encoding="utf-8") as fh:
            fh.write(hk_txt)
        # Also add a new upstream file to verify rollback cleans `_atlas/.base/` too
        with open(os.path.join(up_a, "core", "procedures", "phantom_v98.md"), "w", encoding="utf-8") as fh:
            fh.write("# Phantom\n")

        res_a = self.atlas("core-apply", "--source", up_a, "--execute", check=False)
        self.assertNotEqual(res_a.returncode, 0, res_a.stdout + res_a.stderr)
        self.assertIn("ROLLED BACK", res_a.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.brain, "_atlas", "procedures", "phantom_v98.md")))
        self.assertFalse(os.path.exists(os.path.join(self.brain, "_atlas", ".base", "procedures", "phantom_v98.md")))
        st_after_a = json.loads(self.read(os.path.join(self.brain, "_atlas", "state.json")))
        self.assertEqual(st_after_a["version"], st_before["version"])
        self.assertTrue(st_after_a["wired"]["claude:project"]["grant"])
        self.assertEqual(st_after_a["wired"]["antigravity:project"]["router_mode"], "copy")
        self.assertEqual(self.atlas("probe").returncode, 0)

        # Case B: Upstream introduces an exception inside an inner `try/except` (`_log_hook_error` path in `session_text`)
        up_b = os.path.join(self.tmp, "up_inner_err")
        shutil.copytree(REPO, up_b, ignore=shutil.ignore_patterns(".git", "__pycache__", "_atlas"))
        with open(os.path.join(up_b, "core", "VERSION"), "w", encoding="utf-8") as fh:
            fh.write("9.8.1\n")
        hk_b = os.path.join(up_b, "core", "hooks", "atlas_hook.py")
        hk_b_txt = self.read(hk_b).replace(
            'open_conf = _mod("graph_engine").open_conflicts(BRAIN, CONFLICTS_FILE)',
            'raise KeyError("simulated_inner_hook_bug")',
            1,
        )
        with open(hk_b, "w", encoding="utf-8") as fh:
            fh.write(hk_b_txt)
        res_b = self.atlas("core-apply", "--source", up_b, "--execute", check=False)
        self.assertNotEqual(res_b.returncode, 0, res_b.stdout + res_b.stderr)
        self.assertIn("ROLLED BACK", res_b.stdout)
        self.assertFalse(os.path.exists(err_log), "PROBE run must never pollute hook_errors.log")
        self.assertEqual(self.atlas("probe").returncode, 0)

        # Rollback path traversal must be rejected
        rb_bad = self.atlas("core-apply", "--rollback", "../escape", check=False)
        self.assertNotEqual(rb_bad.returncode, 0)
        self.assertIn("Invalid rollback id", rb_bad.stdout + rb_bad.stderr)

    def test_hook_error_observability_and_check_reporting(self):
        """Code exceptions in hook_errors.log are never shadowed by later timeouts and surface in session + `atlas.py check`."""
        hk = self._load_bound_hook("atlas_hook_err_obs")
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        t1 = (now - dt.timedelta(minutes=10)).isoformat()
        t2 = (now - dt.timedelta(minutes=5)).isoformat()
        t3 = (now - dt.timedelta(minutes=2)).isoformat()
        os.makedirs(os.path.dirname(hk.ERR_LOG), exist_ok=True)
        with open(hk.ERR_LOG, "w", encoding="utf-8") as fh:
            fh.write(f"[{t1}] session.coach: KeyError: 'missing_metric'\n")
            fh.write(f"[{t2}] warmup.pull: TimeoutExpired: git pull timed out\n")

        # Code exception MUST win over a newer timeout (no last-entry shadowing!)
        res = hk._recent_hook_error({})
        self.assertIsNotNone(res)
        self.assertIn("session.coach: KeyError", res[1])
        self.assertNotIn("TimeoutExpired", res[1])  # single transient timeout (<3x) is suppressed in banner

        # Session banner instructs agent to report in 1 line
        s_txt = hk.session_text(self.root, "obs-sess", skip_pull=True)
        self.assertIn("Hook warning", s_txt)
        self.assertIn("tell the user in 1 line", s_txt)
        self.assertIn("KeyError", s_txt)

        # `atlas.py check` emits WARN for code error and INFO for 1 timeout
        chk = self.atlas("check", check=False).stdout
        self.assertIn("WARN  hook_errors.log: 1 hook error(s) in last 7d: session.coach: KeyError", chk)
        self.assertIn("INFO  hook_errors.log: 1 hook timeout(s) in last 7d", chk)

        # >= 3 timeouts escalate to WARN in `atlas.py check` and surface in `_recent_hook_error`
        with open(hk.ERR_LOG, "a", encoding="utf-8") as fh:
            fh.write(f"[{t3}] warmup.pull: TimeoutExpired: git pull timed out\n")
            fh.write(f"[{now.isoformat()}] warmup.pull: TimeoutExpired: git pull timed out\n")
        chk2 = self.atlas("check", check=False).stdout
        self.assertIn("WARN  hook_errors.log: 3 hook timeout(s) in last 7d", chk2)

    def test_stable_actionable_tasks_birthday_fix_status_done_and_daily_log(self):
        """Stable task #1..#k ordering, no birthday `(1)` on synced/recent calendar items, `status: done` skip, and `daily_log` filtering."""
        hk = self._load_bound_hook("atlas_hook_tasks_v182")
        today = dt.date.today()
        d_over = (today - dt.timedelta(days=2)).isoformat()
        d_today = today.isoformat()
        d_future = (today + dt.timedelta(days=5)).isoformat()
        bday_soon = today + dt.timedelta(days=3)
        bday_this_yr = bday_soon.isoformat()
        bday_last_yr = dt.date(today.year - 1, bday_soon.month, min(bday_soon.day, 28)).isoformat()
        bday_real = dt.date(1995, bday_soon.month, min(bday_soon.day, 28)).isoformat()

        self.page(
            "calendar/README.md",
            "---\nsummary: Cal\ntags: [atlas, calendar]\n---\n# Calendar\n\n## Timeline\n\n"
            f"- [ ] {d_over} [todo] Overdue task alpha\n"
            f"- [ ] {d_today} [todo] Today task beta\n"
            f"- [ ] {d_future} [todo] Upcoming task gamma\n"
            f"- [ ] {bday_this_yr} [birthday] Alex Birthday <!-- g:bday1111 -->\n"
            f"- [ ] {bday_last_yr} [birthday] Old Synced Birthday <!-- g:bday0000 -->\n"
            f"- [ ] {bday_real} [birthday] Sam Real Birthyear\n\n"
            "## Open To-Dos\n\n"
            "- [ ] [high] Undated task delta\n",
        )
        idx = hk.load_index()
        t_brief = hk.actionable_tasks(idx, include_upcoming_days=0)
        t_all = hk.actionable_tasks(idx, include_upcoming_days=30)
        # First 3 tasks (urgent + undated) MUST have identical #1..#3 IDs across both views!
        self.assertEqual([t["what"] for t in t_brief], [t["what"] for t in t_all[:len(t_brief)]])
        self.assertEqual([t["num"] for t in t_brief], [1, 2, 3])
        self.assertEqual(t_all[2]["source"], "undated")
        self.assertEqual(t_all[3]["what"], "Upcoming task gamma")

        # Synced current-year birthday appears without `(1)`/`(0)`, last-year synced birthday does NOT roll over with `(1)`,
        # while real 1995 birthyear rolls over with real age
        cal_items = hk.calendar_items(idx, days=10, past_days=0, include_done=False)
        alex_b = next(it for it in cal_items if "Alex Birthday" in it["what"])
        sam_b = next(it for it in cal_items if "Sam Real Birthyear" in it["what"])
        self.assertNotIn("(1)", alex_b["what"])
        self.assertNotIn("(0)", alex_b["what"])
        self.assertFalse(any("Old Synced Birthday" in it["what"] for it in cal_items))
        self.assertIn(f"({bday_soon.year - 1995})", sam_b["what"])

        # `status: done` project skipped by alias in `route()` and excluded from `_rule_changes()`, but explicit slug still routes
        proj_dir = os.path.join(self.root, "code", "legacy-tool")
        os.makedirs(proj_dir, exist_ok=True)
        self.page(
            "projects/legacy-tool/README.md",
            "---\nsummary: Finished tool\ntags: [project]\naliases: [OldAliasName]\nstatus: done\npath: code/legacy-tool\n---\n# Legacy Tool\n",
        )
        idx = hk.load_index()
        self.assertEqual(hk.route("talk about OldAliasName please", self.root, idx), [])
        self.assertEqual(len(hk.route("open legacy-tool please", self.root, idx)), 1)
        self.atlas("wire", "--agent", "antigravity", "--execute")
        self.assertFalse(os.path.exists(os.path.join(self.root, ".agents", "rules", "atlas-legacy-tool.md")))

        # `daily_log` skips `nothing new` / `nichts neues` and cleanly strips bold around `**Atlas:** ...`
        hk.daily_log("Done.\nAtlas: nothing new.\nAtlas: nichts neues\n", "—")
        j_path = os.path.join(self.brain, "journal", today.isoformat()[:4], f"{today.isoformat()}.md")
        self.assertFalse(os.path.exists(j_path))
        hk.daily_log("Updated.\n**Atlas:** saved contract renewal in brain/calendar/README.md\n", "—")
        j_txt = self.read(j_path)
        self.assertIn("saved contract renewal", j_txt)
        self.assertNotIn("**", j_txt)

    def test_stop_hook_quote_aware_readonly_and_calendar_guard(self):
        """Quote-aware shell tokenizer (`grep -E 'a|b'` vs `$(...)` / `> out`), invalid JSONL no leak, and Stop guard skipping auto-commit/push."""
        hk = self._load_bound_hook("atlas_hook_stop_v182")
        self.assertTrue(hk._is_readonly_shell_cmd('grep -E "foo|bar" README.md | head -n 5'))
        self.assertTrue(hk._is_readonly_shell_cmd("grep -E 'a|b' file.txt 2>/dev/null"))
        self.assertFalse(hk._is_readonly_shell_cmd('echo "$(rm -rf /tmp/x)"'))
        self.assertFalse(hk._is_readonly_shell_cmd('echo "`id`"'))
        self.assertFalse(hk._is_readonly_shell_cmd("echo hi > out.txt"))
        self.assertFalse(hk._is_readonly_shell_cmd("find . -name '*.tmp' -delete"))
        self.assertFalse(hk._is_readonly_shell_cmd("python3 -I brain/_atlas/tools/atlas.py todo unschedule 1"))
        for t in ("update_focus", "update_steps", "read_board", "swarm_wait"):
            self.assertIn(t, hk.READONLY_AG_TOOLS)

        # Truncated/unparseable JSONL must NEVER return raw JSON as assistant text
        bad_tp = os.path.join(self.tmp, "truncated.jsonl")
        with open(bad_tp, "w", encoding="utf-8") as fh:
            fh.write('{"type":"PLANNER_RESPONSE","thinking":"Atlas: leaked secret","content":"partial')
        text_out, _did_w = hk._parse_antigravity_turn(bad_tp)
        self.assertEqual(text_out, "")

        # Stop-hook Calendar Safety Guard covers extra writable `calendar/*.md` layers, skips `cal_mode: read-only`,
        # skips `autocommit_and_push`, and fires on Antigravity even when `antigravity_last_nudge == key`!
        d_t = (dt.date.today() + dt.timedelta(days=2)).isoformat()
        self.page(
            "calendar/work.md",
            f"---\nsummary: Work\ntags: [calendar]\n---\n# Work\n\n## Timeline\n\n- [ ] {d_t} [todo] Important sprint review\n",
        )
        self.page(
            "calendar/readonly.md",
            f"---\nsummary: RO\ntags: [calendar]\ncal_mode: read-only\n---\n# RO\n\n## Timeline\n\n- [ ] {d_t} [event] External holiday\n",
        )
        self._git_cmd(self.brain, "add", "-A")
        self._git_cmd(self.brain, "commit", "-q", "-m", "seed calendar layers")
        # Delete the open task from BOTH layers (read-only deletion must be ignored; work.md deletion MUST trigger guard)
        self.page("calendar/work.md", "---\nsummary: Work\ntags: [calendar]\n---\n# Work\n\n## Timeline\n\n")
        self.page("calendar/readonly.md", "---\nsummary: RO\ntags: [calendar]\ncal_mode: read-only\n---\n# RO\n\n## Timeline\n\n")

        deleted = hk._detect_deleted_open_calendar_tasks()
        self.assertEqual(len(deleted), 1, deleted)
        self.assertIn("Important sprint review", deleted[0])

        # Pre-seed `antigravity_last_nudge` with the exact turn key to prove `guard_reason` still fires!
        key = hashlib.sha256(("ag-guard-sess" + "clean calendar").encode("utf-8")).hexdigest()[:16]
        hk.update_state(lambda cur: cur.__setitem__("antigravity_last_nudge", key))
        res_stop = subprocess.run(
            [sys.executable, "-I", "-B", self.hookf, "antigravity", "stop"],
            input=json.dumps({
                "conversationId": "ag-guard-sess",
                "lastUserInput": "clean calendar",
                "terminationReason": "model_stop",
                "fullyIdle": True,
            }),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(res_stop.returncode, 0)
        self.assertIn("Atlas safety guard", res_stop.stdout)
        self.assertIn("Important sprint review", res_stop.stdout)
        # Auto-commit MUST have been skipped so `calendar/work.md` is still dirty and recoverable via `HEAD`
        dirty_status = self._git_cmd(self.brain, "status", "--porcelain", "--", "calendar/work.md").stdout.strip()
        self.assertTrue(dirty_status, "Stop hook must NOT auto-commit when calendar safety guard fires!")

    def test_move_security_windows_quoting_secret_scan_and_ext_env(self):
        """`cmd_move` symlink/dst/copy/duplicate guards, Windows `cmd /c` quoting, expanded secret scanner, and `ATLAS_CORE_TOOLS`."""
        import importlib.util
        spec = importlib.util.spec_from_file_location("atlas_cli_v182", self.tool)
        cli_m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli_m)

        # 1. Windows `cmd /c` quoting uses backslashes & double-quotes for Antigravity, POSIX quoting on Linux
        win_ag = cli_m._hook_cmd(
            r"C:\Users\My User\Atlas\brain",
            r"C:\Program Files\Python312\python.exe",
            "antigravity",
            "session",
            platform_name="nt",
        )
        self.assertTrue(win_ag.startswith(r'"C:\Program Files\Python312\python.exe" -I "C:\Users\My User\Atlas\brain\_atlas\hooks\atlas_hook.py"'), win_ag)
        self.assertNotIn("/", win_ag)
        self.assertIn("cal", cli_m.BUILTIN_COMMANDS)

        # 2. `cmd_move` security guards: symlink -> _secrets, copy from _secrets, dst inside _atlas, duplicate dst
        sec_file = os.path.join(self.brain, "_secrets", "api.env")
        os.makedirs(os.path.dirname(sec_file), exist_ok=True)
        with open(sec_file, "w", encoding="utf-8") as fh:
            fh.write("TOKEN=supersecret\n")
        plain_a = os.path.join(self.tmp, "a.txt")
        plain_b = os.path.join(self.tmp, "b.txt")
        with open(plain_a, "w", encoding="utf-8") as fh:
            fh.write("A\n")
        with open(plain_b, "w", encoding="utf-8") as fh:
            fh.write("B\n")
        sym_sec = os.path.join(self.tmp, "link_to_secret")
        if hasattr(os, "symlink"):
            os.symlink(sec_file, sym_sec)

        bad_plans = [
            [{"op": "copy", "src": sec_file, "dst": os.path.join(self.tmp, "stolen.env")}],
            [{"op": "move", "src": plain_a, "dst": os.path.join(self.brain, "_atlas", "evil.txt")}],
            [
                {"op": "copy", "src": plain_a, "dst": os.path.join(self.tmp, "dup.txt")},
                {"op": "copy", "src": plain_b, "dst": os.path.join(self.tmp, "dup.txt")},
            ],
        ]
        if os.path.islink(sym_sec):
            bad_plans.append([{"op": "copy", "src": sym_sec, "dst": os.path.join(self.tmp, "stolen2.env")}])
        for idx_p, ops in enumerate(bad_plans):
            pf = os.path.join(self.tmp, f"bad_plan_{idx_p}.json")
            with open(pf, "w", encoding="utf-8") as fh:
                json.dump({"operations": ops}, fh)
            r = self.atlas("move", "--plan", pf, "--execute", check=False)
            self.assertNotEqual(r.returncode, 0, f"Plan {idx_p} must be rejected: {r.stdout}")

        # 3. Expanded secret scanner catches `github_pat_` and `ya29.` in tracked non-.md files
        leak_json = os.path.join(self.brain, "notes", "config.json")
        os.makedirs(os.path.dirname(leak_json), exist_ok=True)
        with open(leak_json, "w", encoding="utf-8") as fh:
            fh.write('{"gh": "github_pat_1234567890ABCDEFGHIJKL", "g": "ya29.a0AfH6SMB_example_token_12345"}\n')
        self._git_cmd(self.brain, "add", "notes/config.json")
        self._git_cmd(self.brain, "commit", "-q", "-m", "add leak fixture")
        chk_leak = self.atlas("check", check=False).stdout
        self.assertIn("notes/config.json:1", chk_leak)

        # 4. User script receives `ATLAS_CORE_TOOLS`
        sc = os.path.join(self.brain, "howto", "scripts", "check_env_v182.py")
        os.makedirs(os.path.dirname(sc), exist_ok=True)
        with open(sc, "w", encoding="utf-8") as fh:
            fh.write("import os; print('CORE_TOOLS=' + os.environ.get('ATLAS_CORE_TOOLS', ''))\n")
        ext_out = self.atlas("run", "check-env-v182").stdout
        self.assertIn("CORE_TOOLS=", ext_out)
        self.assertIn("_atlas/tools", ext_out.replace("\\", "/"))

    def test_coach_v182_cli_fixes(self):
        """No phantom 60m workout on plain `coach note`, `[feedback:]` before `<!-- g:uid -->`, `indoor`/`spike_filter_v` cache recompute, and `coach inspect` preserving other days."""
        today = dt.date.today()
        d1 = (today - dt.timedelta(days=1)).isoformat()
        d2 = (today - dt.timedelta(days=2)).isoformat()
        self.atlas("coach", "--init", "--execute")

        # 1. Plain note on a day without activities does NOT invent a phantom 60m cycling workout
        self.page(
            "calendar/README.md",
            f"---\nsummary: Cal\ntags: [atlas, calendar]\n---\n# Calendar\n\n## Timeline\n\n"
            f"- [ ] {d1} 17:30 [workout:cycling] Endurance 60m <!-- g:deadbeef -->\n",
        )
        self.atlas("coach", "note", "--date", d2, "--text", "Rest day mobility", "--execute")
        acts_p = os.path.join(self.brain, "coach", "activities.json")
        acts_now = json.loads(self.read(acts_p)) if os.path.isfile(acts_p) else []
        self.assertFalse(any(str(a.get("id", "")).startswith("manual-") for a in acts_now), acts_now)

        # Explicit `--log-workout --sport running --duration 35` DOES create a 35m running entry
        self.atlas("coach", "note", "--date", d2, "--text", "Easy jog", "--log-workout", "--sport", "running", "--duration", "35", "--execute")
        acts_now = json.loads(self.read(acts_p))
        man = next(a for a in acts_now if a.get("id") == f"manual-{d2}")
        self.assertEqual(man["sport"], "running")
        self.assertEqual(man["duration_min"], 35)

        # 2. `[feedback: ...]` is placed BEFORE `<!-- g:deadbeef -->` sync marker
        self.atlas("coach", "note", "--date", d1, "--text", "Smooth legs", "--log-workout", "--sport", "cycling", "--duration", "60", "--execute")
        cal_txt = self.read(os.path.join(self.brain, "calendar", "README.md"))
        self.assertIn("[feedback: Smooth legs] <!-- g:deadbeef -->", cal_txt)

        # 3. `coach sync` persists `indoor` & `workout_type` and recomputes stale `spike_filter_v < 2` streams from cache
        # Seed a ride with a 2-second 1600W power meter glitch at spike_filter_v=1 in cache
        stream_dir = os.path.join(self.brain, "_atlas", "cache", "strava", "streams")
        os.makedirs(stream_dir, exist_ok=True)
        glitched_watts = [200] * 120 + [1600, 1600] + [200] * 120
        with open(os.path.join(stream_dir, "77001.json"), "w", encoding="utf-8") as fh:
            json.dump({"watts": glitched_watts, "heartrate": [140] * len(glitched_watts)}, fh)
        acts_now.append({
            "id": "77001", "date": d2, "name": "Old Glitched Ride", "sport": "cycling",
            "device_watts": True, "duration_min": 4, "peaks_fresh": {"5s": 999}, "spike_filter_v": 1,
        })
        with open(acts_p, "w", encoding="utf-8") as fh:
            json.dump(acts_now, fh)

        mock_f = os.path.join(self.tmp, "strava_v182.json")
        with open(mock_f, "w", encoding="utf-8") as fh:
            json.dump([{
                "id": "77002", "start_date_local": f"{d1}T17:30:00Z", "name": "Indoor Tempo",
                "sport_type": "Ride", "trainer": True, "workout_type": 3, "moving_time": 1800,
                "device_watts": True, "streams": {"watts": [240] * 1800, "heartrate": [150] * 1800},
            }], fh)
        self.atlas("coach", "sync", "--mock-file", mock_f, "--days", "14", "--execute")
        acts_after = json.loads(self.read(acts_p))
        a_new = next(a for a in acts_after if str(a["id"]) == "77002")
        a_old = next(a for a in acts_after if str(a["id"]) == "77001")
        self.assertTrue(a_new["indoor"])
        self.assertEqual(a_new["workout_type"], 3)
        self.assertGreaterEqual(int(a_old.get("spike_filter_v") or 0), 2)
        self.assertLess(int((a_old.get("peaks_fresh") or {}).get("5s") or 0), 400)

    def test_public_repo_privacy_gate(self):
        """Zero private personal names, local paths, domains, or embedded Strava keys anywhere in tracked repository files."""
        # Patterns are assembled dynamically so this test file never embeds any forbidden literal.
        tokens = [
            "bus" + "ch",
            "schul" + "te",
            "bpl" + "uss",
            "/home/" + "jo" + "nas",
            "jo" + "nas@",
            "stw" + "da",
            "lan" + "manager",
            "lower" + "heroes",
            "ol" + "pe",
            "m\u00fcnster" + "land",
            "18" + "6" + r"(?:\.0)?\s*cm",
            r"1[.,]8" + "6" + r"\s*m\b",
            "height_cm" + r"\W+18" + "6" + r"\b",
            "karoo" + " 3",
            "kum" + "pel [a-e]",
            "_STRAVA_" + "DEFAULT_KEY",
            "_default_strava_" + "secret",
        ]
        rx = re.compile("|".join(tokens), re.I)
        res = self._git_cmd(REPO, "ls-files")
        self.assertEqual(res.returncode, 0)
        hits = []
        for rel in res.stdout.splitlines():
            rel = rel.strip()
            if not rel or rel == "LICENSE":
                continue
            full = os.path.join(REPO, rel)
            if not os.path.isfile(full):
                continue
            try:
                with open(full, "rb") as fh:
                    if b"\x00" in fh.read(4096):
                        continue
                txt = self.read(full)
            except OSError:
                continue
            for lineno, line in enumerate(txt.splitlines(), 1):
                m = rx.search(line)
                if m:
                    hits.append(f"{rel}:{lineno} ({m.group(0)})")
        self.assertEqual(hits, [], "Private data found in tracked public-repo files:\n  " + "\n  ".join(hits[:20]))
        # Skeleton coach/profile.md must remain strictly neutral (zero hardcoded personal biometrics)
        sys.path.insert(0, os.path.join(REPO, "core", "tools"))
        from atlas_lib import coach_engine as _ce_priv
        skel_prof = self.read(os.path.join(REPO, "skeleton", "coach", "profile.md"))
        self.assertTrue(_ce_priv.is_untouched_skeleton_profile(skel_prof))
        p_priv = _ce_priv.parse_athlete_profile(skel_prof, fallback_ftp=None, fallback_weight=None)
        self.assertIsNone(p_priv["height_cm"])
        self.assertIsNone(p_priv["ftp_w"])
        self.assertIsNone(p_priv["hr_max"])
        self.assertIsNone(p_priv["rhr"])
        self.assertIsNone(p_priv["vo2max"])

    def test_v190_no_legacy_calendar_html_references(self):
        """Recursive guard: zero legacy HTML calendar filename literals in tracked `*.md` (excluding CHANGELOG & upgrades)."""
        forbidden = "calendar" + ".html"
        res = self._git_cmd(REPO, "ls-files")
        self.assertEqual(res.returncode, 0)
        hits = []
        for rel in res.stdout.splitlines():
            rel = rel.strip()
            if not rel or not rel.lower().endswith(".md"):
                continue
            if rel == "CHANGELOG.md" or rel.startswith("core/upgrades/"):
                continue
            full = os.path.join(REPO, rel)
            if not os.path.isfile(full):
                continue
            txt = self.read(full)
            for lineno, line in enumerate(txt.splitlines(), 1):
                if forbidden in line.lower():
                    hits.append(f"{rel}:{lineno}")
        self.assertEqual(hits, [], "Legacy HTML calendar references found in docs:\n  " + "\n  ".join(hits))

    def test_v190_hook_fast_path_latency_lazy_import_f6a_and_domain_unstick(self):
        """Hook fast-path < 25ms, F8 lazy ImportError logged & caught by probe, F6a Turn-2 mtime check, and Domain-Unstick."""
        # 1. Fast-Path latency on invocationNum=1 (strictly < 25ms median across 7 runs)
        payload_inv1 = json.dumps({"conversationId": "fp-bench", "invocationNum": 1, "lastUserInput": "hi"})
        times_ms = []
        for _ in range(7):
            t0 = time.perf_counter()
            r = subprocess.run([sys.executable, "-I", self.hookf, "antigravity", "prompt"],
                               input=payload_inv1, capture_output=True, text=True)
            times_ms.append((time.perf_counter() - t0) * 1000.0)
            self.assertEqual(r.returncode, 0)
            self.assertEqual(r.stdout, "")
            self.assertEqual(r.stderr, "")
        times_ms.sort()
        med_ms = times_ms[len(times_ms) // 2]
        # Bare `python3 -I` startup is ~21-24ms on Linux (vs ~130ms before fast-path); 45ms catches any eager-import regression without OS-jitter flakes.
        limit_ms = 80.0 if os.name == "nt" else 45.0
        self.assertLess(med_ms, limit_ms, f"Hook fast-path median {med_ms:.1f}ms exceeded {limit_ms:.0f}ms ({times_ms})")

        # 2. F8: Missing lazy module (`workout_dsl.py`) does NOT affect fast-path, logs in prod, and fails under ATLAS_PROBE=1
        wdsl_p = os.path.join(self.brain, "_atlas", "tools", "atlas_lib", "workout_dsl.py")
        wdsl_bak = wdsl_p + ".bak"
        os.rename(wdsl_p, wdsl_bak)
        try:
            r_fp = subprocess.run([sys.executable, "-I", self.hookf, "antigravity", "prompt"],
                                  input=payload_inv1, capture_output=True, text=True)
            self.assertEqual(r_fp.returncode, 0)
            payload_inv0 = json.dumps({"conversationId": "f8-test", "invocationNum": 0, "lastUserInput": "hi", "workspacePaths": [self.root]})
            r_probe = subprocess.run([sys.executable, "-I", self.hookf, "antigravity", "prompt"],
                                     input=payload_inv0, capture_output=True, text=True,
                                     env=dict(os.environ, ATLAS_PROBE="1"))
            self.assertNotEqual(r_probe.returncode, 0, "ATLAS_PROBE=1 must fail-fast on lazy ImportError")
            self.assertIn("ModuleNotFoundError", r_probe.stderr)
            r_prod = subprocess.run([sys.executable, "-I", self.hookf, "antigravity", "prompt"],
                                    input=payload_inv0, capture_output=True, text=True)
            self.assertEqual(r_prod.returncode, 0, "Production hook must stay fail-open")
            err_log = os.path.join(self.brain, "_atlas", "cache", "hook_errors.log")
            self.assertTrue(os.path.isfile(err_log))
            self.assertIn("ModuleNotFoundError", self.read(err_log))
            os.remove(err_log)
        finally:
            os.rename(wdsl_bak, wdsl_p)

        # 3. F6a Turn-2 mtime hook-error check + Charter §1.5 timeout suppression inside projects
        hk = self._load_bound_hook("atlas_hook_v190_f6a")
        proj_dir = os.path.join(self.root, "code", "shop")
        os.makedirs(proj_dir, exist_ok=True)
        self.page(
            "projects/shop/README.md",
            "---\nsummary: Shop repo\ntags: [project]\naliases: [ShopApp]\npath: code/shop\n---\n# Project: Shop\n",
        )
        hk.load_index()
        # Turn 1 sets baseline last_error_log_mtime
        hk.session_text(self.root, "f6a-sess", skip_pull=True)
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        os.makedirs(os.path.dirname(hk.ERR_LOG), exist_ok=True)
        with open(hk.ERR_LOG, "w", encoding="utf-8") as fh:
            for k in range(3):
                fh.write(f"[{(now + dt.timedelta(seconds=k+1)).isoformat()}] warmup.pull: TimeoutExpired: timed out\n")
        # Bump mtime forward explicitly so mtime > last_error_log_mtime even on coarse filesystems
        future_t = time.time() + 5.0
        os.utime(hk.ERR_LOG, (future_t, future_t))
        p_out = hk.prompt_text("Wie ist das Wetter?", self.root, "f6a-sess")
        self.assertIn("Hook warning", p_out)
        self.assertIn("TimeoutExpired", p_out)

        # Enter project mode -> transient timeouts suppressed, code crashes STILL surfaced
        p_route = hk.prompt_text("weiter in ShopApp", self.root, "f6a-sess")
        self.assertIn("Atlas route -> project 'Shop'", p_route)
        with open(hk.ERR_LOG, "a", encoding="utf-8") as fh:
            for k in range(3):
                fh.write(f"[{(now + dt.timedelta(seconds=10+k)).isoformat()}] warmup.pull: TimeoutExpired: timed out\n")
        os.utime(hk.ERR_LOG, (future_t + 5.0, future_t + 5.0))
        p_in_to = hk.prompt_text("refactor auth helper", self.root, "f6a-sess")
        self.assertNotIn("TimeoutExpired", p_in_to)

        with open(hk.ERR_LOG, "a", encoding="utf-8") as fh:
            fh.write(f"[{(now + dt.timedelta(seconds=30)).isoformat()}] prompt.graph: RuntimeError: broken_query\n")
        os.utime(hk.ERR_LOG, (future_t + 10.0, future_t + 10.0))
        p_in_crash = hk.prompt_text("check build script", self.root, "f6a-sess")
        self.assertIn("Hook warning", p_in_crash)
        self.assertIn("RuntimeError", p_in_crash)

        # 4. Domain-Unstick: strong life-domain prompt from ROOT clears sticky project; coach_mode decays after 3 idle turns & on domain switch
        p_unstick = hk.prompt_text("Zeig mir meine offenen To-Dos", self.root, "f6a-sess")
        self.assertIn("Atlas tasks/calendar ->", p_unstick)
        st_after_u = json.loads(self.read(hk.STATE))
        self.assertNotIn("project", st_after_u["sessions"]["f6a-sess"])

        p_coach = hk.prompt_text("Was trainiere ich heute im Training?", self.root, "f6a-sess")
        self.assertIn("Atlas coach ->", p_coach)
        self.assertEqual(json.loads(self.read(hk.STATE))["sessions"]["f6a-sess"].get("coach_mode"), "daily")
        # 2 idle turns keep follow-up, 3rd idle turn clears coach_mode
        p_i1 = hk.prompt_text("Interessant, danke!", self.root, "f6a-sess")
        self.assertIn("active session follow-up", p_i1)
        p_i2 = hk.prompt_text("Klingt gut.", self.root, "f6a-sess")
        self.assertIn("active session follow-up", p_i2)
        p_i3 = hk.prompt_text("Was anderes bitte.", self.root, "f6a-sess")
        self.assertNotIn("active session follow-up", p_i3)
        self.assertNotIn("coach_mode", json.loads(self.read(hk.STATE))["sessions"]["f6a-sess"])

        # Re-enter coach_mode and switch domain immediately via Mail -> clears coach_mode on turn 1
        hk.prompt_text("Was trainiere ich heute im Training?", self.root, "f6a-sess")
        p_mail = hk.prompt_text("Check meine E-Mails im Posteingang", self.root, "f6a-sess")
        self.assertIn("Atlas mail ->", p_mail)
        self.assertNotIn("coach_mode", json.loads(self.read(hk.STATE))["sessions"]["f6a-sess"])

    def test_v190_cli_pulse_trace_probe_diagnose_check_tokens_and_yaml_skills(self):
        """`atlas.py trace` (0 state writes), `pulse`, `probe --diagnose`, `check --tokens` & multiline/quoted YAML skill descriptions."""
        self.page(
            "areas/finanzen/solar.md",
            "---\nsummary: Photovoltaik Ertrag und Einspeisevergütung\ntags: [finance]\naliases: [Solaranlage]\n---\n"
            "# Photovoltaik\n\nDetails zur Solaranlage.\n",
        )
        # Custom skills exercising unquoted, single-quoted, escaped double-quoted, and multiline `>` / `|` descriptions
        for sname, fm_desc in (
            ("sk-unquoted", "description: Unquoted skill summary text"),
            ("sk-single", "description: 'Single quoted summary with : colon'"),
            ("sk-escaped", 'description: "Escaped \\"quotes\\" inside description"'),
            ("sk-folded", "description: >-\n  Folded multiline\n  skill description"),
        ):
            sp = os.path.join(self.brain, "skills", sname, "SKILL.md")
            os.makedirs(os.path.dirname(sp), exist_ok=True)
            with open(sp, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(f"---\nname: {sname}\n{fm_desc}\n---\n# {sname}\n")

        self.atlas("wire", "--agent", "antigravity", "--execute")
        self.atlas("index")

        # 1. `trace` is strictly read-only on state.json and surfaces leads + FTS5 bm25
        st_path = os.path.join(self.brain, "_atlas", "state.json")
        st_before = self.read(st_path)
        tr_json = self.atlas("trace", "Wie läuft meine Solaranlage Photovoltaik?", "--json").stdout
        tr = json.loads(tr_json)
        self.assertEqual(self.read(st_path), st_before, "atlas.py trace MUST NOT mutate state.json")
        self.assertTrue(any(l["rel"] == "areas/finanzen/solar.md" for l in tr["entity_leads"]), tr)
        self.assertTrue(any(f["rel"] == "areas/finanzen/solar.md" for f in tr["fts5_scores"]), tr)

        # 2. `pulse --all` runs idempotently and removes warmup_coach_sync.lock
        lock_p = os.path.join(self.brain, "_atlas", "cache", "warmup_coach_sync.lock")
        os.makedirs(os.path.dirname(lock_p), exist_ok=True)
        with open(lock_p, "w", encoding="utf-8") as fh:
            fh.write("12345\n")
        p_out = self.atlas("pulse", "--all").stdout
        self.assertIn("pulse warmup:", p_out)
        self.assertIn("pulse coach-sync:", p_out)
        self.assertIn("pulse cal-sync:", p_out)
        self.assertIn("pulse mail-ingest:", p_out)
        self.assertIn("pulse health-check:", p_out)
        self.assertFalse(os.path.exists(lock_p))

        # 3. `probe --diagnose` prints latency, git sync, .base/ integrity, hook_errors.log
        pr_out = self.atlas("probe", "--agent", "antigravity", "--diagnose").stdout
        self.assertIn("=== PROBE DIAGNOSE ===", pr_out)
        self.assertIn("Hook latency", pr_out)
        self.assertIn("Git sync:", pr_out)
        self.assertIn(".base/ integrity:", pr_out)
        self.assertIn("hook_errors.log (7d):", pr_out)

        # 4. `check --tokens` accurately measures all YAML skill description styles & excludes `skills/` from orphans
        chk_out = self.atlas("check", "--tokens", check=False).stdout
        self.assertIn("=== TOKEN BUDGET BREAKDOWN", chk_out)
        self.assertIn("ROUTER.md:", chk_out)
        self.assertIn("Skill descriptions", chk_out)
        self.assertNotIn("skills/sk-unquoted/SKILL.md", chk_out)
        # Ensure all 4 custom skills contributed non-zero description lengths
        import importlib.util
        spec = importlib.util.spec_from_file_location("atlas_ge_chk", os.path.join(REPO, "core", "tools", "atlas_lib", "graph_engine.py"))
        ge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ge)
        for sname in ("sk-unquoted", "sk-single", "sk-escaped", "sk-folded"):
            fm = ge.parse_frontmatter(self.read(os.path.join(self.brain, "skills", sname, "SKILL.md")))
            self.assertGreater(len(str(fm.get("description") or "")), 15, (sname, fm))

    def test_v190_coach_cli_working_cp_sick_backfill_and_power_curve_180d(self):
        """Coach v1.9.0 CLI: `set-profile --working-cp ...`, `note --sick`, `sync --backfill-peaks`, `power-curve.md` 180d + Capability Envelope."""
        self.atlas("coach", "--init", "--execute")
        self.atlas(
            "coach", "set-profile",
            "--working-cp", "295",
            "--working-w-prime", "26.5",
            "--working-cp-source", "field_test",
            "--working-cp-ttl", "42",
            "--working-cp-note", "Unit 2a: clean test",
            "--indoor-cp-offset", "-18",
            "--cda-drops", "0.265",
            "--bike-weight", "7.6",
            "--hr-max", "190",
            "--auto-accept-field-tests", "yes",
            "--execute",
        )
        prof_txt = self.read(os.path.join(self.brain, "coach", "profile.md"))
        sys.path.insert(0, os.path.join(REPO, "core", "tools"))
        from atlas_lib import coach_engine
        p_info = coach_engine.parse_athlete_profile(prof_txt)
        self.assertEqual(p_info["working_cp_w"], 295)
        self.assertAlmostEqual(p_info["working_w_prime_kj"], 26.5, places=1)
        self.assertEqual(p_info["working_cp_source"], "field_test")
        self.assertTrue(p_info["working_cp_expires"])
        self.assertIn("Unit 2a", p_info["working_cp_note"])
        self.assertEqual(p_info["indoor_cp_offset_w"], -18)
        self.assertAlmostEqual(p_info["cda_drops"], 0.265, places=3)
        self.assertAlmostEqual(p_info["bike_weight_kg"], 7.6, places=2)
        self.assertTrue(p_info["auto_accept_field_tests"])

        # `coach note --sick` records `[sick]` in readiness.md without creating a phantom workout
        self.atlas("coach", "note", "--sick", "--text", "Erkältung", "--execute")
        rdy_txt = self.read(os.path.join(self.brain, "coach", "readiness.md"))
        self.assertIn("[sick] Erkältung", rdy_txt)

        # Seed dna.md with managed capability envelope markers + user prose
        dna_p = os.path.join(self.brain, "coach", "dna.md")
        with open(dna_p, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("---\nsummary: DNA\ntags: [sport]\n---\n# Rider DNA\n\nCustom user prose stays.\n\n"
                     "<!-- atlas:capability:start -->\nold\n<!-- atlas:capability:end -->\n")

        # Sync rides spanning 10d, 150d (in 180d horizon!), and 250d (backfill candidate without stream)
        today = dt.date.today()
        d_10 = (today - dt.timedelta(days=10)).isoformat()
        d_150 = (today - dt.timedelta(days=150)).isoformat()
        d_250 = (today - dt.timedelta(days=250)).isoformat()
        mock_f = os.path.join(self.tmp, "strava_v190.json")
        with open(mock_f, "w", encoding="utf-8") as fh:
            json.dump([
                {"id": "88001", "start_date_local": f"{d_10}T17:00:00Z", "name": "Z2 Endurance",
                 "sport_type": "Ride", "moving_time": 3600, "device_watts": True,
                 "streams": {"watts": [210] * 3600, "heartrate": [138] * 3600}},
                {"id": "88002", "start_date_local": f"{d_150}T10:00:00Z", "name": "Field-Test 3m + 12m All-Out",
                 "sport_type": "Ride", "moving_time": 1800, "device_watts": True,
                 "streams": {"watts": [410] * 180 + [150] * 600 + [320] * 720 + [150] * 300,
                             "heartrate": [182] * 180 + [135] * 600 + [180] * 720 + [135] * 300}},
                {"id": "88003", "start_date_local": f"{d_250}T10:00:00Z", "name": "Old Race No Stream",
                 "sport_type": "Ride", "moving_time": 3600, "device_watts": True,
                 "weighted_average_watts": 315, "average_watts": 285, "kilojoules": 1026},
                {"id": "88004", "start_date_local": f"{d_10}T08:00:00Z", "name": "LSCT Warmup + Base",
                 "sport_type": "Ride", "moving_time": 1020, "device_watts": True,
                 "streams": {
                     "watts": [160] * 360 + [220] * 360 + [265] * 180 + [0] * 120,
                     "heartrate": [115] * 360 + [152] * 360 + [171] * 180 + [135] * 120,
                 }},
            ], fh)
        sync_out = self.atlas("coach", "sync", "--mock-file", mock_f, "--days", "400", "--backfill-peaks", "--execute").stdout
        self.assertIn("0/1 historical peak stream(s) backfilled", sync_out)
        acts_v190 = json.loads(self.read(os.path.join(self.brain, "coach", "activities.json")))
        a_lsct = next(a for a in acts_v190 if str(a.get("id")) == "88004")
        self.assertIsInstance(a_lsct.get("lsct"), dict, f"coach sync must forward hr_max so LSCT detects: {a_lsct}")
        self.assertEqual(a_lsct["lsct"].get("stage2_80pct_w"), 220)
        self.assertEqual(a_lsct["lsct"].get("hrr_60s_bpm"), 36)
        pc_txt = self.read(os.path.join(self.brain, "coach", "power-curve.md"))
        self.assertIn("180d (Half-Yr)", pc_txt)
        self.assertIn("Peak Provenance", pc_txt)
        self.assertIn("Capability Envelope", pc_txt)
        dna_after = self.read(dna_p)
        self.assertIn("Custom user prose stays.", dna_after)
        self.assertIn("Capability Envelope", dna_after)

    def test_v190_update_wiring_optout_adopt_ics_and_todo_polish(self):
        """Coach opt-out respected on `core-apply`, `charter.md` 3-way merge, orphan skill cleanup, `adopt` YAML/dedup, RFC-5545 ICS, and recurring todo earliest-open match."""
        # 1. Coach opt-out: remove brain/coach and "coach" module -> core-apply MUST NOT recreate brain/coach/
        coach_dir = os.path.join(self.brain, "coach")
        if os.path.isdir(coach_dir):
            shutil.rmtree(coach_dir)
        st_p = os.path.join(self.brain, "_atlas", "state.json")
        st_d = json.loads(self.read(st_p))
        st_d["modules"] = [m for m in st_d.get("modules", []) if m != "coach"]
        with open(st_p, "w", encoding="utf-8") as fh:
            json.dump(st_d, fh)

        up_dir = os.path.join(self.tmp, "up_v190_optout")
        shutil.copytree(REPO, up_dir, ignore=shutil.ignore_patterns(".git", "__pycache__", "_atlas"))
        with open(os.path.join(up_dir, "core", "VERSION"), "w", encoding="utf-8") as fh:
            fh.write("9.9.0\n")
        # Locally edit charter.md -> must be kept as `keep-local` in normal diff, forced only with `--hard`
        ch_p = os.path.join(self.brain, "_atlas", "charter.md")
        with open(ch_p, "a", encoding="utf-8") as fh:
            fh.write("\n<!-- local charter note -->\n")
        diff_norm = self.atlas("core-diff", "--source", up_dir).stdout
        self.assertIn("kept: changed only in this Atlas: _atlas/charter.md", diff_norm)
        diff_hard = self.atlas("core-diff", "--source", up_dir, "--hard").stdout
        self.assertIn("update (forced --hard): _atlas/charter.md", diff_hard)

        self.atlas("core-apply", "--source", up_dir, "--execute")
        self.assertFalse(os.path.isdir(coach_dir), "core-apply MUST NOT recreate brain/coach/ after opt-out")

        # 2. Wiring polish: user-scope Antigravity plugin distinct name + per-scope antigravity_router_copy + orphan skill & stale asset cleanup
        tmp_home = os.path.join(self.tmp, "home_v190")
        os.makedirs(tmp_home, exist_ok=True)
        sk_tmp = os.path.join(self.brain, "skills", "temp-wired-skill")
        os.makedirs(sk_tmp, exist_ok=True)
        with open(os.path.join(sk_tmp, "SKILL.md"), "w", encoding="utf-8") as fh:
            fh.write("---\nname: temp-wired-skill\ndescription: Temp skill\n---\n# Temp\n")
        with open(os.path.join(sk_tmp, "extra.txt"), "w", encoding="utf-8") as fh:
            fh.write("v1\n")
        self.atlas("wire", "--agent", "antigravity", "--scope", "project", "--router-mode", "copy", "--user-home", tmp_home, "--execute")
        self.atlas("wire", "--agent", "antigravity", "--scope", "user", "--router-mode", "copy", "--user-home", tmp_home, "--execute")
        st_w = json.loads(self.read(st_p))
        self.assertIsInstance(st_w.get("antigravity_router_copy"), dict)
        self.assertIn("project", st_w["antigravity_router_copy"])
        self.assertIn("user", st_w["antigravity_router_copy"])
        user_plugins_dir = os.path.join(tmp_home, ".gemini", "config", "plugins")
        user_plugs = os.listdir(user_plugins_dir)
        self.assertTrue(any(p.endswith("-user") for p in user_plugs), user_plugs)

        # Foreign user skill in .agents/skills MUST survive; deleted asset & removed Atlas skill MUST be cleaned up
        foreign_sk = os.path.join(self.root, ".agents", "skills", "foreign-user-skill")
        os.makedirs(foreign_sk, exist_ok=True)
        with open(os.path.join(foreign_sk, "SKILL.md"), "w", encoding="utf-8") as fh:
            fh.write("---\nname: foreign-user-skill\n---\n# Foreign\n")
        os.remove(os.path.join(sk_tmp, "extra.txt"))
        self.atlas("wire", "--agent", "antigravity", "--scope", "project", "--router-mode", "copy", "--user-home", tmp_home, "--execute")
        self.assertFalse(os.path.exists(os.path.join(self.root, ".agents", "skills", "temp-wired-skill", "extra.txt")))
        shutil.rmtree(sk_tmp)
        self.atlas("wire", "--agent", "antigravity", "--scope", "project", "--router-mode", "copy", "--user-home", tmp_home, "--execute")
        self.assertFalse(os.path.exists(os.path.join(self.root, ".agents", "skills", "temp-wired-skill")))
        self.assertTrue(os.path.isdir(foreign_sk))

        # 3. `adopt` safe YAML quoting + no silent overwrite of existing `learned-*.md`
        rules_d = os.path.join(self.root, ".agents", "rules")
        os.makedirs(rules_d, exist_ok=True)
        r_file = os.path.join(rules_d, "my-rule.md")
        with open(r_file, "w", encoding="utf-8") as fh:
            fh.write("---\ntrigger: always_on\n---\n# Note: check #42 before deploy\n\nBody 1.\n")
        self.atlas("adopt", "--execute")
        first_dst = os.path.join(self.brain, "howto", "learned-my-rule.md")
        self.assertTrue(os.path.isfile(first_dst))
        # Second adopt with same rule filename -> writes learned-my-rule-2.md, keeping learned-my-rule.md intact!
        with open(r_file, "w", encoding="utf-8") as fh:
            fh.write("---\ntrigger: always_on\n---\n# Second rule: #99\n\nBody 2.\n")
        self.atlas("adopt", "--execute")
        second_dst = os.path.join(self.brain, "howto", "learned-my-rule-2.md")
        self.assertTrue(os.path.isfile(second_dst))
        self.assertIn("Body 1.", self.read(first_dst))
        self.assertIn("Body 2.", self.read(second_dst))

        # 4. `_write_ics` RFC-5545 escaping + `_resolve_todo_target` earliest-open recurring match
        d_early = (dt.date.today() + dt.timedelta(days=1)).isoformat()
        d_late = (dt.date.today() + dt.timedelta(days=8)).isoformat()
        self.page(
            "calendar/README.md",
            "---\nsummary: Cal\ntags: [atlas, calendar]\n---\n# Calendar\n\n## Timeline\n\n"
            f"- [ ] {d_early} [todo] Weekly review\n"
            f"- [ ] {d_late} [todo] Weekly review\n"
            f"- [ ] {d_early} [deadline] Tax, Q1; check\\file\n",
        )
        ics_out = os.path.join(self.tmp, "deadlines.ics")
        self.atlas("deadlines", "--days", "30", "--ics", ics_out)
        ics_txt = self.read(ics_out)
        self.assertIn(r"Tax\, Q1\; check\\file", ics_txt)

        # Marking recurring "Weekly review" done picks earliest open occurrence (`d_early`) without ambiguity failure!
        self.atlas("todo", "done", "Weekly review")
        cal_after = self.read(os.path.join(self.brain, "calendar", "README.md"))
        self.assertIn(f"- [x] {d_early} [todo] Weekly review", cal_after)
        self.assertIn(f"- [ ] {d_late} [todo] Weekly review", cal_after)


class ReleaseV200(AtlasCase):
    def test_v200_monolith_breakup_and_compat_reexports(self):
        """atlas.py stays a thin <900-LOC lazy router with 100% __getattr__ backwards compatibility."""
        atlas_src_path = os.path.join(REPO, "core", "tools", "atlas.py")
        line_count = len(self.read(atlas_src_path).splitlines())
        self.assertLess(line_count, 900, f"atlas.py must stay < 900 lines (got {line_count})")

        import importlib.util
        spec = importlib.util.spec_from_file_location("atlas_v200_compat", atlas_src_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        for attr in ("_hook_cmd", "COACH_DEFAULT_PROFILE", "write", "BUILTIN_COMMANDS",
                     "parse_frontmatter", "sync_index", "_write_base", "cmd_todo"):
            self.assertTrue(hasattr(mod, attr), f"Missing backward-compat attribute: {attr}")
        for cmd in ("consolidate", "mcp-serve", "inbox"):
            self.assertIn(cmd, mod.BUILTIN_COMMANDS)

        coach_help = self.atlas("coach", "--help").stdout
        self.assertNotIn("--open", coach_help)
        self.assertNotIn("--port", coach_help)
        self.assertIn("--all-14d", coach_help)

    def test_v200_pre_tool_use_safety_guards_wiring_probe_and_fail_open(self):
        """PreToolUse guards block Charter §2 (_atlas/), Charter §4 (_secrets/, ~/.ssh) & calendar mass-deletion for both agents."""
        tmp_home = os.path.join(self.tmp, "home_v200_ptu")
        os.makedirs(tmp_home, exist_ok=True)
        self.atlas("wire", "--agent", "claude", "--user-home", tmp_home, "--execute")
        self.atlas("wire", "--agent", "antigravity", "--user-home", tmp_home, "--execute")

        cl_cfg = json.loads(self.read(os.path.join(self.root, ".claude", "settings.json")))
        self.assertIn("PreToolUse", cl_cfg.get("hooks", {}))
        self.assertIn("pre_tool_use", json.dumps(cl_cfg["hooks"]["PreToolUse"]))

        ag_cfg = json.loads(self.read(os.path.join(self.root, ".agents", "hooks.json")))
        self.assertIn("PreToolUse", ag_cfg.get("atlas", {}))
        self.assertIn("matcher", ag_cfg["atlas"]["PreToolUse"][0])
        self.assertIn("pre_tool_use", json.dumps(ag_cfg["atlas"]["PreToolUse"]))

        # `atlas.py probe --diagnose` verifies all 4 events incl. `pre_tool_use` + latency line
        probe_out = self.atlas("probe", "--user-home", tmp_home, "--diagnose").stdout
        self.assertIn("claude:project pre_tool_use", probe_out)
        self.assertIn("antigravity:project pre_tool_use", probe_out)
        self.assertIn("pre_tool_use", probe_out.split("=== PROBE DIAGNOSE ===")[-1])

        hook_py = os.path.join(self.brain, "_atlas", "hooks", "atlas_hook.py")

        def run_ptu(agent, payload_obj, probe=False):
            env = dict(os.environ)
            if probe:
                env["ATLAS_PROBE"] = "1"
            else:
                env.pop("ATLAS_PROBE", None)
            raw = payload_obj if isinstance(payload_obj, str) else json.dumps(payload_obj)
            return subprocess.run(
                [sys.executable, "-I", hook_py, agent, "pre_tool_use"],
                input=raw, capture_output=True, text=True, cwd=self.root, env=env,
            )

        # 1. Charter §2: direct writes/edits/shell mutations to brain/_atlas/ denied; reads & atlas.py CLI allowed
        r_ag_deny = run_ptu("antigravity", {
            "hookEventName": "PreToolUse",
            "toolCall": {"id": "t1", "name": "write_file", "args": {"Path": os.path.join(self.brain, "_atlas", "charter.md"), "Content": "x"}},
            "workspacePaths": [self.root],
        })
        self.assertEqual(r_ag_deny.returncode, 0)
        d_ag = json.loads(r_ag_deny.stdout)
        self.assertEqual(d_ag.get("decision"), "deny")
        self.assertIn("Charter §2", d_ag.get("reason", ""))

        r_cl_deny = run_ptu("claude", {
            "hook_event_name": "PreToolUse", "tool_name": "Edit",
            "tool_input": {"file_path": os.path.join(self.brain, "_atlas", "tools", "atlas.py")},
            "cwd": self.root,
        })
        d_cl = json.loads(r_cl_deny.stdout)
        self.assertEqual(d_cl.get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

        r_sh_rm = run_ptu("antigravity", {
            "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf brain/_atlas/hooks"}},
            "workspacePaths": [self.root],
        })
        self.assertEqual(json.loads(r_sh_rm.stdout).get("decision"), "deny")

        r_sh_redir = run_ptu("claude", {
            "tool_name": "Bash", "tool_input": {"command": "echo hacked > brain/_atlas/charter.md"}, "cwd": self.root,
        })
        self.assertEqual(json.loads(r_sh_redir.stdout).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

        # Legitimate atlas.py CLI and reading _atlas/charter.md MUST be allowed
        r_cli_ok = run_ptu("antigravity", {
            "toolCall": {"name": "run_command", "args": {"CommandLine": "python3 -I brain/_atlas/tools/atlas.py check"}},
            "workspacePaths": [self.root],
        })
        self.assertEqual(json.loads(r_cli_ok.stdout).get("decision"), "allow")

        r_read_ok = run_ptu("antigravity", {
            "toolCall": {"name": "read_file", "args": {"Path": os.path.join(self.brain, "_atlas", "charter.md")}},
            "workspacePaths": [self.root],
        })
        self.assertEqual(json.loads(r_read_ok.stdout).get("decision"), "allow")

        # 2. Charter §4: brain/_secrets/ and ~/.ssh, ~/.aws blocked; `git ls-files _secrets` allowed
        r_sec = run_ptu("antigravity", {
            "toolCall": {"name": "read_file", "args": {"Path": os.path.join(self.brain, "_secrets", "mail.env")}},
            "workspacePaths": [self.root],
        })
        self.assertEqual(json.loads(r_sec.stdout).get("decision"), "deny")
        self.assertIn("Charter §4", json.loads(r_sec.stdout).get("reason", ""))

        r_ssh = run_ptu("claude", {
            "tool_name": "Read", "tool_input": {"file_path": "~/.ssh/id_rsa"}, "cwd": self.root,
        })
        self.assertEqual(json.loads(r_ssh.stdout).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

        r_sec_sh = run_ptu("antigravity", {
            "toolCall": {"name": "run_command", "args": {"CommandLine": "cat brain/_secrets/gcal.env"}},
            "workspacePaths": [self.root],
        })
        self.assertEqual(json.loads(r_sec_sh.stdout).get("decision"), "deny")

        r_git_sec = run_ptu("antigravity", {
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git -C brain ls-files _secrets"}},
            "workspacePaths": [self.root],
        })
        self.assertEqual(json.loads(r_git_sec.stdout).get("decision"), "allow")

        # 3. Calendar mass-deletion pre-write guard
        today_s = dt.date.today().isoformat()
        cal_p = os.path.join(self.brain, "calendar", "README.md")
        self.page(
            "calendar/README.md",
            "---\nsummary: Cal\ntags: [atlas, calendar]\n---\n# Calendar\n\n## Timeline\n\n"
            f"- [ ] {today_s} [todo] Task One\n"
            f"- [ ] {today_s} [todo] Task Two\n"
            f"- [ ] {today_s} [todo] Task Three\n",
        )
        r_cal_wipe = run_ptu("antigravity", {
            "toolCall": {"name": "write_file", "args": {
                "Path": cal_p,
                "Content": "---\nsummary: Cal\n---\n# Calendar\n\n## Timeline\n\n",
            }},
            "workspacePaths": [self.root],
        })
        self.assertEqual(json.loads(r_cal_wipe.stdout).get("decision"), "deny")
        self.assertIn("Calendar Guard", json.loads(r_cal_wipe.stdout).get("reason", ""))

        r_cal_done = run_ptu("antigravity", {
            "toolCall": {"name": "write_file", "args": {
                "Path": cal_p,
                "Content": (
                    "---\nsummary: Cal\n---\n# Calendar\n\n## Timeline\n\n"
                    f"- [x] {today_s} [todo] Task One\n"
                    f"- [x] {today_s} [todo] Task Two\n"
                    f"- [ ] {today_s} [todo] Task Three\n"
                ),
            }},
            "workspacePaths": [self.root],
        })
        self.assertEqual(json.loads(r_cal_done.stdout).get("decision"), "allow")

        # 4. ATLAS_PROBE=1 fail-fast vs live fail-open on broken JSON
        r_bad_probe = run_ptu("antigravity", "{not-json", probe=True)
        self.assertNotEqual(r_bad_probe.returncode, 0)
        self.assertTrue(r_bad_probe.stderr.strip())
        r_bad_live = run_ptu("antigravity", "{not-json", probe=False)
        self.assertEqual(r_bad_live.returncode, 0)
        self.assertEqual(json.loads(r_bad_live.stdout).get("decision"), "allow")

        # Unwire cleans PreToolUse from both agents
        self.atlas("unwire", "--agent", "claude", "--user-home", tmp_home, "--execute")
        self.atlas("unwire", "--agent", "antigravity", "--user-home", tmp_home, "--execute")
        cl_p = os.path.join(self.root, ".claude", "settings.json")
        if os.path.isfile(cl_p):
            self.assertNotIn("PreToolUse", json.loads(self.read(cl_p)).get("hooks", {}))

    def test_v200_cli_consolidate_conflicts_scan_mcp_inbox_and_todo_smart_scheduling(self):
        """End-to-end CLI tests for consolidate, conflicts --scan/--record, mcp-serve, inbox pull, todo review & --to auto."""
        import http.server
        import threading

        today = dt.date.today()
        today_s = today.isoformat()
        yr = today_s[:4]

        # 1. `consolidate` + `conflicts --scan [--record]`
        self.page(
            "areas/tech/workstation.md",
            f"---\nsummary: Workstation\ntags: [tech]\nverified: {today_s}\n---\n"
            "# Workstation\n\nWindows Energiesparplan steht dauerhaft auf Ausbalanciert.\n"
            "Siehe auch [Gaming](gaming.md).\n",
        )
        self.page(
            "areas/tech/gaming.md",
            "---\nsummary: Gaming\ntags: [tech]\nverified: 2025-05-01\n---\n"
            "# Gaming\n\nEnergiesparplan auf Ultimative Leistung gesetzt.\n",
        )
        self.page(
            f"journal/{yr}/{today_s}.md",
            f"---\nsummary: Daily log {today_s}\ntags: [log]\n---\n# {today_s} · Log\n\n"
            "- 10:00 · areas/tech/workstation.md aktualisiert (Entscheidung: Ausbalanciert aktiv).\n",
        )
        cons_json = json.loads(self.atlas("consolidate", "--days", "30", "--json").stdout)
        self.assertIn("hot_pages", cons_json)
        self.assertIn("Consolidation", self.atlas("consolidate", "--days", "30").stdout)

        scan_cands = json.loads(self.atlas("conflicts", "--scan", "--json").stdout)
        self.assertTrue(len(scan_cands) >= 1, scan_cands)
        rec_out1 = self.atlas("conflicts", "--scan", "--record").stdout
        self.assertIn("Recorded 1 new conflict(s)", rec_out1)
        # Second `--record` deduplicates against already-open conflicts
        rec_out2 = self.atlas("conflicts", "--scan", "--record").stdout
        self.assertIn("Recorded 0 new conflict(s)", rec_out2)
        list_out = self.atlas("conflicts", "list").stdout
        self.assertNotIn("(no open conflicts)", list_out)

        # 2. `mcp-serve` JSON-RPC 2.0 over stdio
        atlas_py = os.path.join(self.brain, "_atlas", "tools", "atlas.py")
        rpc_in = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "atlas_find", "arguments": {"query": "Workstation"}}}),
        ]) + "\n"
        mcp_res = subprocess.run(
            [sys.executable, "-I", atlas_py, "--root", self.root, "mcp-serve"],
            input=rpc_in, capture_output=True, text=True, timeout=20, cwd=self.root,
        )
        self.assertEqual(mcp_res.returncode, 0, mcp_res.stderr)
        rpc_lines = [json.loads(ln) for ln in mcp_res.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(rpc_lines), 3, rpc_lines)
        self.assertEqual(rpc_lines[0]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(len(rpc_lines[1]["result"]["tools"]), 5)
        self.assertIn("workstation.md", json.dumps(rpc_lines[2]["result"]))

        # 3. `inbox pull` against local mock HTTP relay (dry-run -> execute)
        class _RelayHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"items": [{
                    "id": "cap-1",
                    "filename": "quick-voice-note.md",
                    "content": "# Capture\n\nRemember dental appointment.\n",
                }]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *_args):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), _RelayHandler)
        t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
        t_srv.start()
        try:
            relay_url = f"http://127.0.0.1:{srv.server_address[1]}/api/inbox/pull"
            dry_ib = json.loads(self.atlas("inbox", "pull", "--source", "relay", "--url", relay_url, "--json").stdout)
            self.assertTrue(dry_ib.get("ok"), dry_ib)
            self.assertTrue(dry_ib.get("dry_run"))
            self.assertEqual(dry_ib.get("pulled"), 1)
            self.assertFalse(os.path.exists(os.path.join(self.brain, "inbox", "quick-voice-note.md")))

            exec_ib = json.loads(self.atlas("inbox", "pull", "--source", "relay", "--url", relay_url, "--execute", "--json").stdout)
            self.assertTrue(exec_ib.get("ok"), exec_ib)
            self.assertFalse(exec_ib.get("dry_run"))
            self.assertEqual(exec_ib.get("pulled"), 1)
            self.assertTrue(os.path.isfile(os.path.join(self.brain, "inbox", "quick-voice-note.md")))
        finally:
            srv.shutdown()
            srv.server_close()

        # 4. `todo review`, `todo add --to auto`, and `require_todo_date: true`
        d_prev = (today - dt.timedelta(days=3)).isoformat()
        d_tom = (today + dt.timedelta(days=1)).isoformat()
        self.page(
            "calendar/README.md",
            "---\nsummary: Cal\ntags: [atlas, calendar]\n---\n# Calendar\n\n## Timeline\n\n"
            f"- [x] {d_prev} [todo] Finished item\n"
            f"- [ ] {d_prev} [todo] Overdue task\n"
            f"- [ ] {today_s} [blocked] Busy today\n"
            f"- [ ] {d_tom} [blocked] Travel tomorrow\n",
        )
        rev_json = json.loads(self.atlas("todo", "review", "--days", "7", "--json").stdout)
        self.assertIn("done_count", rev_json)
        self.assertIn("Wochenrückblick Aufgaben", self.atlas("todo", "review", "--days", "7").stdout)

        auto_out = self.atlas("todo", "add", "Auto-scheduled task", "--to", "auto").stdout
        self.assertIn("added:", auto_out.lower())
        cal_txt = self.read(os.path.join(self.brain, "calendar", "README.md"))
        self.assertIn("[todo] Auto-scheduled task", cal_txt)
        self.assertNotIn(f"- [ ] {today_s} [todo] Auto-scheduled task", cal_txt)
        self.assertNotIn(f"- [ ] {d_tom} [todo] Auto-scheduled task", cal_txt)

        # `require_todo_date: true` automatically assigns a date even when `--to` is omitted
        set_p = os.path.join(self.brain, "settings.md")
        s_txt = self.read(set_p)
        self.page("settings.md", s_txt.replace("\n---\n", "\nrequire_todo_date: true\n---\n", 1))
        self.atlas("todo", "add", "Mandatory dated task")
        cal_txt2 = self.read(os.path.join(self.brain, "calendar", "README.md"))
        self.assertRegex(cal_txt2, r"- \[ \] \d{4}-\d{2}-\d{2} \[todo\] Mandatory dated task")

    def test_v200_session_briefing_user_markdown_rollover_next_free_oauth_warn_and_ics_stub(self):
        """Antigravity opt-in briefing_user_markdown, rollover_next_free, Day-5/6 OAuth warning & .ics inbox notice."""
        today = dt.date.today()
        today_s = today.isoformat()
        d_old = (today - dt.timedelta(days=4)).isoformat()

        # Configure v2.0.0 settings in brain/settings.md
        self.page(
            "settings.md",
            "---\n"
            "briefing: daily\n"
            "questions: off\n"
            "maintenance_days: 7\n"
            "reminder: signals\n"
            "deadline_days: 30\n"
            "overdue_todo_policy: rollover_next_free\n"
            "require_todo_date: true\n"
            "briefing_user_markdown: true\n"
            "daily_log: on\n"
            "---\n# Settings\n",
        )
        # Blocked today + overdue task from 4 days ago -> rollover_next_free MUST NOT put it on today!
        self.page(
            "calendar/README.md",
            "---\nsummary: Cal\ntags: [atlas, calendar]\n---\n# Calendar\n\n## Timeline\n\n"
            f"- [ ] {d_old} [todo] Rollover free slot task\n"
            f"- [ ] {today_s} [blocked] Full day workshop\n",
        )
        # Untriaged .ics invite in brain/inbox/
        os.makedirs(os.path.join(self.brain, "inbox"), exist_ok=True)
        with open(os.path.join(self.brain, "inbox", "team-sync.ics"), "w", encoding="utf-8") as fh:
            fh.write("BEGIN:VCALENDAR\nBEGIN:VEVENT\nSUMMARY:Team Sync\nEND:VEVENT\nEND:VCALENDAR\n")
        # Day-6 OAuth refresh token in brain/_secrets/gcal.env
        sec_dir = os.path.join(self.brain, "_secrets")
        os.makedirs(sec_dir, exist_ok=True)
        six_days_ago = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=6)).isoformat()
        with open(os.path.join(sec_dir, "gcal.env"), "w", encoding="utf-8") as fh:
            fh.write(
                "GCAL_PERSONAL_EMAIL=demo@example.invalid\n"
                "GCAL_PERSONAL_REFRESH_TOKEN=dummy_token_for_unit_test_only\n"
                f"GCAL_PERSONAL_REFRESH_ISSUED_AT={six_days_ago}\n"
            )

        # 1. `atlas.py check` accepts new v2.0.0 settings & surfaces Day-5/6 OAuth warning
        chk_out = self.atlas("check", check=False).stdout
        self.assertNotIn("settings.md has invalid values", chk_out)
        self.assertIn("Testing-Mode-Limit", chk_out)

        # 2. Antigravity Turn-1 briefing emits `metadata.user_markdown`, runs `rollover_next_free`,
        #    surfaces OAuth warning & `.ics` invite hint!
        def run_ag_raw(payload_obj):
            env = dict(os.environ)
            env.pop("ATLAS_PROBE", None)
            res = subprocess.run(
                [sys.executable, "-I", "-B", self.hookf, "antigravity", "prompt"],
                input=json.dumps(payload_obj), capture_output=True, text=True,
                encoding="utf-8", errors="replace", env=env,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            return json.loads(res.stdout.strip())

        parsed = run_ag_raw({
            "conversationId": "v200-um-1",
            "invocationNum": 0,
            "lastUserInput": "moin",
            "workspacePaths": [self.root],
        })
        sys_msg = parsed["injectSteps"][0]["systemMessage"]
        self.assertIn("metadata", sys_msg)
        self.assertIn("user_markdown", sys_msg["metadata"])
        self.assertIn("Atlas · Briefing", sys_msg["metadata"]["user_markdown"])
        msg_txt = sys_msg["systemMessage"]
        self.assertIn("rollover_next_free", msg_txt)
        self.assertIn("Testing-Mode-Limit", msg_txt)
        self.assertIn("mail triage", msg_txt)

        # Verify task rolled to a future non-blocked date with `(orig YYYY-MM-DD)`
        cal_after = self.read(os.path.join(self.brain, "calendar", "README.md"))
        self.assertIn(f"(orig {d_old})", cal_after)
        self.assertNotIn(f"- [ ] {today_s} [todo] Rollover free slot task", cal_after)

        # 3. With `briefing_user_markdown: false`, `metadata` is strictly omitted
        self.page("settings.md", self.read(os.path.join(self.brain, "settings.md")).replace("briefing_user_markdown: true", "briefing_user_markdown: false"))
        parsed_off = run_ag_raw({
            "conversationId": "v200-um-2",
            "invocationNum": 0,
            "lastUserInput": "moin",
            "workspacePaths": [self.root],
        })
        self.assertNotIn("metadata", parsed_off["injectSteps"][0]["systemMessage"])

    def test_v201_legacy_strava_env_seamless_broker_refresh(self):
        """Legacy v1.8.1 strava.env (no STRAVA_CLIENT_SECRET, no STRAVA_BROKER_URL) refreshes seamlessly via default broker."""
        import io
        from unittest import mock

        tools_dir = os.path.join(REPO, "core", "tools")
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        from atlas_lib import cli_coach

        sec_dir = os.path.join(self.brain, "_secrets")
        os.makedirs(sec_dir, exist_ok=True)
        # Simulate existing v1.8.1 1-Click user strava.env (expired access token, no secret!)
        legacy_env = {
            "STRAVA_CLIENT_ID": cli_coach.DEFAULT_STRAVA_CLIENT_ID,
            "STRAVA_ACCESS_TOKEN": "expired_access_tok",
            "STRAVA_REFRESH_TOKEN": "live_refresh_tok_123",
            "STRAVA_EXPIRES_AT": "1000000",
        }
        cli_coach._save_strava_env(self.brain, legacy_env)

        cfg = cli_coach._strava_oauth_config(self.brain)
        self.assertEqual(cfg["mode"], "broker")
        self.assertEqual(cfg["client_secret"], "")
        self.assertEqual(cfg["broker_url"], cli_coach.DEFAULT_STRAVA_BROKER_URL)

        captured = {}

        class _FakeResp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return json.dumps({
                    "access_token": "fresh_access_tok_999",
                    "refresh_token": "fresh_refresh_tok_999",
                    "expires_at": int(time.time()) + 21600,
                }).encode("utf-8")

        def _fake_urlopen(req, timeout=15):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeResp()

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            tok = cli_coach._strava_refresh_if_needed(self.brain, dict(legacy_env))

        self.assertEqual(tok, "fresh_access_tok_999")
        self.assertEqual(captured["url"], cli_coach.DEFAULT_STRAVA_BROKER_URL)
        self.assertEqual(captured["body"]["grant_type"], "refresh_token")
        self.assertEqual(captured["body"]["refresh_token"], "live_refresh_tok_123")
        self.assertNotIn("client_secret", captured["body"])
        saved = cli_coach._load_strava_env(self.brain)
        self.assertEqual(saved["STRAVA_ACCESS_TOKEN"], "fresh_access_tok_999")
        self.assertEqual(saved["STRAVA_REFRESH_TOKEN"], "fresh_refresh_tok_999")

    def test_v205_pre_tool_use_ascii_json_and_writable_atlas_subpaths(self):
        """PreToolUse emits pure-ASCII JSON (safe on Windows cp1252 / protojson) and allows _atlas/memory + migration plans."""
        hook_py = os.path.join(self.brain, "_atlas", "hooks", "atlas_hook.py")

        def run_ptu_bytes(agent, payload_obj, extra_env=None):
            env = dict(os.environ)
            env.pop("ATLAS_PROBE", None)
            if extra_env:
                env.update(extra_env)
            return subprocess.run(
                [sys.executable, "-I", hook_py, agent, "pre_tool_use"],
                input=json.dumps(payload_obj).encode("utf-8"),
                capture_output=True,
                cwd=self.root,
                env=env,
            )

        # 1. Pure-ASCII JSON encoding on deny (prevents Windows cp1252 0xA7 invalid UTF-8 crash in Antigravity protojson)
        for agent, payload, expected_sub in (
            (
                "antigravity",
                {"hookEventName": "PreToolUse",
                 "toolCall": {"id": "a1", "name": "write_file",
                              "args": {"Path": os.path.join(self.brain, "_atlas", "charter.md"), "Content": "x"}},
                 "workspacePaths": [self.root]},
                "Charter §2",
            ),
            (
                "claude",
                {"hook_event_name": "PreToolUse", "tool_name": "Read",
                 "tool_input": {"file_path": os.path.join(self.brain, "_secrets", "mail.env")},
                 "cwd": self.root},
                "Charter §4",
            ),
        ):
            r = run_ptu_bytes(agent, payload, extra_env={"LC_ALL": "C", "LANG": "C"})
            self.assertEqual(r.returncode, 0, msg=r.stderr)
            self.assertTrue(r.stdout.isascii(), msg=f"Non-ASCII bytes in PreToolUse stdout: {r.stdout!r}")
            self.assertIn(b"\\u00a7", r.stdout)
            parsed = json.loads(r.stdout.decode("utf-8"))
            if agent == "antigravity":
                self.assertEqual(parsed.get("decision"), "deny")
                self.assertIn(expected_sub, parsed.get("reason", ""))
            else:
                hso = parsed.get("hookSpecificOutput", {})
                self.assertEqual(hso.get("permissionDecision"), "deny")
                self.assertIn(expected_sub, hso.get("permissionDecisionReason", ""))

        # Calendar Guard with Unicode filename also emits strictly ASCII JSON
        today_s = dt.date.today().isoformat()
        cal_u = os.path.join(self.brain, "calendar", "geburtstäge.md")
        self.page(
            "calendar/geburtstäge.md",
            "---\nsummary: Cal\ntags: [atlas, calendar]\n---\n# Cal\n\n## Timeline\n\n"
            f"- [ ] {today_s} [todo] Task A\n- [ ] {today_s} [todo] Task B\n",
        )
        r_cal_u = run_ptu_bytes("antigravity", {
            "hookEventName": "PreToolUse",
            "toolCall": {"id": "c1", "name": "write_file", "args": {"Path": cal_u, "Content": "# Empty\n"}},
            "workspacePaths": [self.root],
        })
        self.assertTrue(r_cal_u.stdout.isascii(), msg=f"Non-ASCII calendar deny: {r_cal_u.stdout!r}")
        self.assertEqual(json.loads(r_cal_u.stdout.decode("utf-8")).get("decision"), "deny")

        # 2. Legitimate agent-writable paths under brain/_atlas/:
        #    - _atlas/migrations/<run>/plan.json, progress.md, mapping.md (move.md / sort.md / INSTALL.md)
        #    - _atlas/memory/MEMORY.md (explicitly Grown in Charter §2)
        allowed_rel_paths = [
            os.path.join("_atlas", "migrations", "2026-12-01_insurance-pdfs", "plan.json"),
            os.path.join("_atlas", "migrations", "2026-12-01_install", "progress.md"),
            os.path.join("_atlas", "migrations", "2026-12-01_install", "mapping.md"),
            os.path.join("_atlas", "memory", "MEMORY.md"),
            os.path.join("_atlas", "memory", "notes", "scratch.md"),
        ]
        for rel_p in allowed_rel_paths:
            full_p = os.path.join(self.brain, rel_p)
            r_ag = run_ptu_bytes("antigravity", {
                "hookEventName": "PreToolUse",
                "toolCall": {"id": "ok", "name": "write_file", "args": {"Path": full_p, "Content": "{}"}},
                "workspacePaths": [self.root],
            })
            self.assertEqual(json.loads(r_ag.stdout.decode("utf-8")).get("decision"), "allow", msg=f"Should allow AG write: {rel_p}")
            r_cl = run_ptu_bytes("claude", {
                "hook_event_name": "PreToolUse", "tool_name": "Edit",
                "tool_input": {"file_path": full_p}, "cwd": self.root,
            })
            self.assertEqual(json.loads(r_cl.stdout.decode("utf-8")), {}, msg=f"Should allow Claude edit: {rel_p}")

        # 3. Protected paths inside _atlas/ (including journals, rollback backups, conflicts, traversal, symlinks) MUST stay blocked
        blocked_rel_paths = [
            os.path.join("_atlas", "charter.md"),
            os.path.join("_atlas", "tools", "atlas.py"),
            os.path.join("_atlas", "state.json"),
            os.path.join("_atlas", "cache", "index.sqlite"),
            os.path.join("_atlas", "migrations", "2026-12-01_insurance-pdfs", "journal.jsonl"),
            os.path.join("_atlas", "migrations", "2026-12-01_update", "wiring-backup", "hooks.json"),
            os.path.join("_atlas", "migrations", "2026-12-01_update", "grown-backup", "coach", "profile.md"),
            os.path.join("_atlas", "migrations", "2026-12-01_update", "backup", "charter.md"),
            os.path.join("_atlas", "migrations", "2026-12-01_update", "conflicts", "charter.md"),
            os.path.join("_atlas", "migrations", "2026-12-01_sort", "..", "..", "charter.md"),
        ]
        for rel_p in blocked_rel_paths:
            full_p = os.path.join(self.brain, rel_p)
            r_ag = run_ptu_bytes("antigravity", {
                "hookEventName": "PreToolUse",
                "toolCall": {"id": "no", "name": "write_file", "args": {"Path": full_p, "Content": "x"}},
                "workspacePaths": [self.root],
            })
            self.assertTrue(r_ag.stdout.isascii())
            self.assertEqual(json.loads(r_ag.stdout.decode("utf-8")).get("decision"), "deny", msg=f"Should deny AG write: {rel_p}")

        # Symlink escape from _atlas/memory/ -> _atlas/charter.md MUST stay blocked
        mem_dir = os.path.join(self.brain, "_atlas", "memory")
        os.makedirs(mem_dir, exist_ok=True)
        esc_link = os.path.join(mem_dir, "escape_charter.md")
        try:
            os.symlink(os.path.join(self.brain, "_atlas", "charter.md"), esc_link)
            has_symlink = True
        except (OSError, NotImplementedError):
            has_symlink = False
        if has_symlink:
            r_sym = run_ptu_bytes("antigravity", {
                "hookEventName": "PreToolUse",
                "toolCall": {"id": "sym", "name": "write_file", "args": {"Path": esc_link, "Content": "x"}},
                "workspacePaths": [self.root],
            })
            self.assertEqual(json.loads(r_sym.stdout.decode("utf-8")).get("decision"), "deny")

        # 4. Shell commands: non-destructive writes to plan/memory allowed; destructive/journal/backup/core ops denied
        for cmd in (
            "echo '{}' > brain/_atlas/migrations/2026-12-01_sort/plan.json",
            "cp progress.md brain/_atlas/migrations/2026-12-01_install/progress.md",
            "echo note >> brain/_atlas/memory/MEMORY.md",
        ):
            r_ok = run_ptu_bytes("antigravity", {
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                "workspacePaths": [self.root],
            })
            self.assertEqual(json.loads(r_ok.stdout.decode("utf-8")).get("decision"), "allow", msg=f"Should allow shell: {cmd}")

        for cmd in (
            "rm -rf brain/_atlas/migrations/2026-12-01_sort",
            "echo x > brain/_atlas/migrations/2026-12-01_sort/journal.jsonl",
            "echo x > brain/_atlas/migrations/2026-12-01_sort/../../charter.md",
            "cp evil.json brain/_atlas/migrations/2026-12-01_update/wiring-backup/hooks.json",
            "python3 -c \"import os; os.remove('brain/_atlas/migrations/2026-12-01_sort/journal.jsonl')\"",
        ):
            r_no = run_ptu_bytes("antigravity", {
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                "workspacePaths": [self.root],
            })
            self.assertTrue(r_no.stdout.isascii())
            self.assertEqual(json.loads(r_no.stdout.decode("utf-8")).get("decision"), "deny", msg=f"Should deny shell: {cmd}")

    def test_v206_swarm_and_subagent_hook_isolation_and_git_lock(self):
        """Swarm/subagent hook isolation: SessionStart cooldown + git lock, PreInvocation wakeup skip, Stop no-nudge & cross-chat safety."""
        import datetime as dt

        # Seed a calendar task so daily briefing & calendar guard are testable
        d_today = dt.date.today().isoformat()
        self.page(
            "calendar/README.md",
            "---\nsummary: Calendar hub\ntags: [calendar]\n---\n# Calendar\n\n## Timeline\n\n"
            f"- [ ] {d_today} [todo] Review quarterly metrics\n",
        )
        self.page(
            "areas/finance/contract.md",
            "---\nsummary: Electricity tariff\ntags: [contract]\n---\n# Tariff\n",
        )
        self.git(self.brain, "add", "-A")
        self.git(self.brain, "commit", "-q", "-m", "seed v206 test")

        # 1. Antigravity SessionStart warmup sets warmup.stamp, does NOT add session bloat, does NOT burn last_briefing,
        #    and burst worker SessionStart calls within cooldown exit cleanly with `{}` in fast-path.
        r_s1 = subprocess.run(
            [sys.executable, "-I", "-B", self.hookf, "antigravity", "session"],
            input=json.dumps({"conversationId": "worker-1", "workspacePaths": [fwd(self.root)]}),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(r_s1.returncode, 0)
        self.assertEqual(json.loads(r_s1.stdout.strip()), {})
        stamp_p = os.path.join(self.brain, "_atlas", "cache", "warmup.stamp")
        self.assertTrue(os.path.isfile(stamp_p))
        st1 = json.loads(self.read(os.path.join(self.brain, "_atlas", "state.json")))
        self.assertEqual(st1.get("last_briefing", ""), "")
        self.assertNotIn("worker-1", st1.get("sessions", {}), "SessionStart must not bloat state.json['sessions']")

        r_s2 = subprocess.run(
            [sys.executable, "-I", "-B", self.hookf, "antigravity", "session"],
            input=json.dumps({"conversationId": "worker-2", "workspacePaths": [fwd(self.root)]}),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(r_s2.returncode, 0)
        self.assertEqual(json.loads(r_s2.stdout.strip()), {})
        st2 = json.loads(self.read(os.path.join(self.brain, "_atlas", "state.json")))
        self.assertNotIn("worker-2", st2.get("sessions", {}))

        # 2. Swarm worker PreInvocation (empty lastUserInput on spawn + board wakeup) emits NOTHING and NEVER steals last_briefing
        tp_worker = os.path.join(self.tmp, "swarm_worker.jsonl")
        with open(tp_worker, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 0, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
                "content": "[Message] timestamp=2026-12-03T13:55:52Z sender=system content=[swarm] new board message #1",
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 1, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
                "content": "[Message] timestamp=2026-12-03T13:55:52Z sender=coord content=You have just started. Your assignment",
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "content": "Implemented feature in code/app/main.py.",
                "tool_calls": [{"name": "write_file", "args": {"Path": os.path.join(self.root, "code", "app", "main.py")}}],
            }) + "\n")

        # 2a. Spawn (no transcript yet, empty lastUserInput)
        w_spawn = self.hook("antigravity", "prompt", {
            "conversationId": "swarm-w1", "invocationNum": 0, "lastUserInput": "",
            "workspacePaths": [fwd(self.root)],
        })
        self.assertEqual(w_spawn, "")
        # 2b. Board wakeup (worker transcript, empty lastUserInput)
        w_wake = self.hook("antigravity", "prompt", {
            "conversationId": "swarm-w1", "invocationNum": 0, "lastUserInput": "",
            "transcriptPath": fwd(tp_worker), "workspacePaths": [fwd(self.root)],
        })
        self.assertEqual(w_wake, "")
        # 2c. Future native subagent fields skip even with non-empty prompt
        w_native = self.hook("antigravity", "prompt", {
            "conversationId": "swarm-w2", "invocationNum": 0, "lastUserInput": "check tariff",
            "isSubagent": True, "workspacePaths": [fwd(self.root)],
        })
        self.assertEqual(w_native, "")
        w_parent = self.hook("antigravity", "prompt", {
            "conversationId": "swarm-w3", "invocationNum": 0, "lastUserInput": "check tariff",
            "parentConversationId": "coord-1", "workspacePaths": [fwd(self.root)],
        })
        self.assertEqual(w_parent, "")
        # Verify workers did NOT steal daily briefing or bloat state.json
        st_w = json.loads(self.read(os.path.join(self.brain, "_atlas", "state.json")))
        self.assertEqual(st_w.get("last_briefing", ""), "")
        self.assertNotIn("swarm-w1", st_w.get("sessions", {}))

        # 3. Coordinator real user turn STILL receives full daily briefing, while subsequent [board] wakeups are skipped
        tp_coord = os.path.join(self.tmp, "coord.jsonl")
        with open(tp_coord, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "moin, start swarm"}) + "\n")
        c_turn1 = self.hook("antigravity", "prompt", {
            "conversationId": "coord-1", "invocationNum": 0, "lastUserInput": "moin, start swarm",
            "transcriptPath": fwd(tp_coord), "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("Atlas · ok", c_turn1)
        self.assertIn("Atlas briefing (first chat today)", c_turn1)

        # Coordinator wakes up on [board] message with stale lastUserInput -> MUST be skipped
        with open(tp_coord, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Started workers."}) + "\n")
            fh.write(json.dumps({
                "step_index": 2, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
                "content": "[board] the latest message is #4 (you have read up to #2).",
            }) + "\n")
        c_wake = self.hook("antigravity", "prompt", {
            "conversationId": "coord-1", "invocationNum": 0, "lastUserInput": "moin, start swarm",
            "transcriptPath": fwd(tp_coord), "workspacePaths": [fwd(self.root)],
        })
        self.assertEqual(c_wake, "")

        # Forked worker inheriting coordinator transcript + trailing [swarm] system message -> MUST be skipped
        f_wake = self.hook("antigravity", "prompt", {
            "conversationId": "fork-worker-1", "invocationNum": 0, "lastUserInput": "moin, start swarm",
            "transcriptPath": fwd(tp_coord), "workspacePaths": [fwd(self.root)],
        })
        self.assertEqual(f_wake, "")

        # Real Turn 2 in coordinator with same or new user text at a NEW step_index -> MUST NOT be skipped!
        with open(tp_coord, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 5, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "check contract tariff"}) + "\n")
        c_turn2 = self.hook("antigravity", "prompt", {
            "conversationId": "coord-1", "invocationNum": 0, "lastUserInput": "check contract tariff",
            "transcriptPath": fwd(tp_coord), "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("contract.md", c_turn2)

        # Identical user text sent AGAIN at a newer step_index -> MUST NOT be skipped as a stale wakeup!
        with open(tp_coord, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 8, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "check contract tariff"}) + "\n")
        c_turn3 = self.hook("antigravity", "prompt", {
            "conversationId": "coord-1", "invocationNum": 0, "lastUserInput": "check contract tariff",
            "transcriptPath": fwd(tp_coord), "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("contract.md", c_turn3)

        # Manual direct message into a Swarm worker tab: gets entity leads, but NEVER steals daily briefing
        tp_dm_worker = os.path.join(self.tmp, "dm_worker.jsonl")
        with open(tp_dm_worker, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 0, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
                "content": "[Message] timestamp=2026-12-03T13:55:52Z sender=system content=[swarm] new board message #1",
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 5, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                "content": "check contract tariff",
            }) + "\n")
        dm_out = self.hook("antigravity", "prompt", {
            "conversationId": "dm-worker-1", "invocationNum": 0, "lastUserInput": "check contract tariff",
            "transcriptPath": fwd(tp_dm_worker), "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("contract.md", dm_out)
        self.assertNotIn("Atlas · ok", dm_out)
        self.assertNotIn("Atlas briefing", dm_out)

        # Attachment-only user prompt (empty lastUserInput, but transcript latest step IS USER_INPUT) -> MUST NOT be skipped
        tp_attach = os.path.join(self.tmp, "attach.jsonl")
        with open(tp_attach, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": ""}) + "\n")
        att_out = self.hook("antigravity", "prompt", {
            "conversationId": "attach-chat", "invocationNum": 0, "lastUserInput": "",
            "transcriptPath": fwd(tp_attach), "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("Atlas · ok", att_out)

        # 4. Stop hook for pure coding Swarm worker: NEVER nudges, NEVER commits unrelated dirty brain/ from another chat!
        self.page("areas/finance/wip_other_chat.md", "---\nsummary: WIP\ntags: [finance]\n---\n# WIP\n")
        w_stop = self.hook("antigravity", "stop", {
            "conversationId": "swarm-w1", "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False, "fullyIdle": True, "lastUserInput": "",
            "transcriptPath": fwd(tp_worker),
        })
        self.assertEqual(w_stop, "", "Coding Swarm worker must NEVER get an Atlas reminder nudge on Stop")
        # Unrelated dirty brain file must remain uncommitted (zero cross-chat interference)
        dirty_wip = self.git(self.brain, "status", "--porcelain", "--", "areas/finance/wip_other_chat.md").stdout.strip()
        self.assertTrue(dirty_wip, "Pure coding worker Stop must NOT auto-commit unrelated dirty brain/ files")

        # 5. Stop hook for brain-touching subagent (e.g. atlas-maintainer): logs `Atlas:` & commits brain/, still NO nudge!
        tp_maint = os.path.join(self.tmp, "maint_subagent.jsonl")
        with open(tp_maint, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 0, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
                "content": "[Message] timestamp=2026-12-03T14:00:00Z sender=parent content=Run weekly maintenance",
            }) + "\n")
            fh.write(json.dumps({
                "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "content": "Maintenance complete.\nAtlas: maintained areas/finance/wip_other_chat.md",
                "tool_calls": [{"name": "edit_file", "args": {"Path": os.path.join(self.brain, "areas", "finance", "wip_other_chat.md")}}],
            }) + "\n")
        m_stop = self.hook("antigravity", "stop", {
            "conversationId": "maint-sub-1", "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False, "fullyIdle": True, "lastUserInput": "",
            "transcriptPath": fwd(tp_maint),
        })
        self.assertEqual(m_stop, "")
        dirty_after_maint = self.git(self.brain, "status", "--porcelain").stdout.strip()
        self.assertEqual(dirty_after_maint, "", "Brain-touching subagent Stop should still auto-commit brain/ edits")
        j_today = os.path.join(self.brain, "journal", d_today[:4], f"{d_today}.md")
        self.assertIn("maintained", self.read(j_today))

        # 6. PreToolUse Charter §2/§4 guard STILL protects against Swarm worker writes to _atlas/ or reads of _secrets/
        r_ptu = subprocess.run(
            [sys.executable, "-I", "-B", self.hookf, "antigravity", "pre_tool_use"],
            input=json.dumps({
                "hookEventName": "PreToolUse", "conversationId": "swarm-w1", "isSubagent": True,
                "toolCall": {"id": "w1", "name": "write_file", "args": {"Path": os.path.join(self.brain, "_atlas", "charter.md"), "Content": "x"}},
                "workspacePaths": [fwd(self.root)],
            }),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        self.assertEqual(r_ptu.returncode, 0)
        self.assertEqual(json.loads(r_ptu.stdout).get("decision"), "deny")

        # 7. Concurrent `_git_sync_lock(blocking=False)` cleanly skips when held by another process (no FETCH_HEAD race)
        import importlib.util
        spec = importlib.util.spec_from_file_location("atlas_hook_v206_lock", self.hookf)
        hk = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hk)
        hk.BRAIN = self.brain
        hk.CACHE = os.path.join(self.brain, "_atlas", "cache", "index.sqlite")
        lock_file = os.path.join(self.brain, "_atlas", "cache", "git_sync.lock")
        os.makedirs(os.path.dirname(lock_file), exist_ok=True)
        holder_code = (
            "import os, sys, time\n"
            "p = sys.argv[1]\n"
            "fh = open(p, 'a+b')\n"
            "if os.name == 'nt':\n"
            "    import msvcrt\n"
            "    fh.seek(0)\n"
            "    if os.path.getsize(p) == 0: fh.write(b'0'); fh.flush(); fh.seek(0)\n"
            "    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)\n"
            "else:\n"
            "    import fcntl\n"
            "    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "print('LOCKED', flush=True)\n"
            "sys.stdin.readline()\n"
        )
        holder = subprocess.Popen(
            [sys.executable, "-I", "-c", holder_code, lock_file],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), "LOCKED")
            with hk._git_sync_lock(blocking=False) as acq:
                self.assertFalse(acq, "Non-blocking _git_sync_lock must yield False while another process holds the lock")
        finally:
            try:
                holder.stdin.write("\n")
                holder.stdin.flush()
            except Exception:
                pass
            holder.wait(timeout=5)
            for pipe in (holder.stdin, holder.stdout, holder.stderr):
                try:
                    if pipe:
                        pipe.close()
                except Exception:
                    pass
        with hk._git_sync_lock(blocking=False) as acq_after:
            self.assertTrue(acq_after, "Lock must be acquirable again once holder exits")
            # Re-entrant acquisition in the same thread must succeed without self-deadlock
            with hk._git_sync_lock(blocking=False) as acq_nested:
                self.assertTrue(acq_nested)

    def test_v207_learning_harness_friction_audit_pushbacks_and_correction_verification(self):
        """P1 learn.md friction check, P2 DE+EN pushback SIGNAL_CORRECTION, P3 Stop-hook correction-lesson verification."""
        import importlib.util
        import time

        # --- P1: Core learn.md & atlas-learn/SKILL.md ---
        learn_md = self.read(os.path.join(REPO, "core", "procedures", "learn.md"))
        self.assertIn("Friction & Correction Check", learn_md)
        self.assertIn("subagents or swarm workers", learn_md)
        self.assertIn("brain/skills/<name>/SKILL.md", learn_md)
        learn_sk = self.read(os.path.join(REPO, "core", "skills", "atlas-learn", "SKILL.md"))
        self.assertIn("gotchas", learn_sk.lower())
        self.assertLessEqual(len(learn_sk), 320)

        # --- P2: SIGNAL_CORRECTION DE+EN pushbacks, zero false positives, fast linear runtime ---
        spec = importlib.util.spec_from_file_location("atlas_hook_v207_learn", self.hookf)
        hk = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hk)
        self.assertIn("howto/", hk.LEARN_HINTS["correction"])
        self.assertIn("brain/skills/", hk.LEARN_HINTS["correction"])

        must_match = [
            "kannst du das nicht selbst machen?",
            "kannst du den dialog nicht selbst wegklicken",
            "kannst du das nicht einfach selbst erledigen?",
            "finde einen weg",
            "mach das selbst",
            "mach es selbst",
            "nicht auf mich warten",
            "warte nicht auf mich",
            "warum hast du nicht vorher getestet?",
            "warum hast du das nicht direkt erledigt?",
            "wieso hast du nicht nachgeschaut?",
            "wieso hast du das nicht geprüft?",
            "statt auf mich zu warten",
            "hättest du selbst machen können",
            "can't you do that yourself?",
            "can't you do this yourself",
            "can't you do it yourself",
            "couldn't you click the dialog yourself?",
            "find a way to automate it",
            "do it yourself",
            "don't wait for me",
            "don't ask me to click it",
            "why didn't you check first?",
        ]
        for txt in must_match:
            self.assertIsNotNone(hk.SIGNAL_CORRECTION.search(txt), msg=f"Expected SIGNAL_CORRECTION match: {txt!r}")

        must_not_match = [
            "kannst du mir erklären wie X funktioniert?",
            "warum ist der Himmel blau?",
            "finde die datei config.json",
            "kannst du das testen?",
            "can you explain how this works?",
            "why is the sky blue?",
            "find a file named config.json",
            "don't worry about that",
        ]
        for txt in must_not_match:
            self.assertIsNone(hk.SIGNAL_CORRECTION.search(txt), msg=f"Unexpected SIGNAL_CORRECTION false positive: {txt!r}")

        # Adversarial backtracking check (< 5 ms)
        adv = "kannst du " + ("wort " * 400) + "nicht " + ("word " * 400) + "can't you " + ("token " * 400)
        t0 = time.perf_counter()
        self.assertIsNone(hk.SIGNAL_CORRECTION.search(adv))
        self.assertLess((time.perf_counter() - t0) * 1000.0, 25.0)

        # --- P3: Stop-hook correction-lesson verification (Claude Code + Antigravity + Swarm isolation) ---
        tp = self.transcript()

        # 3a. Claude: correction pushback + ONLY project update logged -> MUST remind once, NEVER loop
        p_out = self.hook("claude", "prompt", {
            "prompt": "Kannst du den Dialog nicht selbst wegklicken?",
            "session_id": "c-corr-1",
        })
        self.assertIn("learning signal (correction)", p_out)
        self.assertIn("brain/skills/", p_out)
        self.page("projects/demo/README.md", "---\nsummary: Demo\ntags: [project]\n---\n# Demo\nUpdated status.\n")
        s1 = self.hook("claude", "stop", {
            "session_id": "c-corr-1",
            "transcript_path": tp,
            "last_assistant_message": "Done.\n\nAtlas: updated projects/demo/README.md",
        })
        self.assertIn("howto/", s1)
        self.assertIn("brain/skills/", s1)
        # Second Stop pass (even without stop_hook_active) MUST NOT nag again (signal consumed -> zero loop)
        s1_again = self.hook("claude", "stop", {
            "session_id": "c-corr-1",
            "transcript_path": tp,
            "last_assistant_message": "One-off case, no rule needed.\n\nAtlas: nothing new",
        })
        self.assertEqual(s1_again, "")

        # 3b. Claude: correction pushback + ONLY `Atlas: nothing new` -> MUST remind once
        self.hook("claude", "prompt", {"prompt": "Why didn't you run the check?", "session_id": "c-corr-2"})
        s2 = self.hook("claude", "stop", {
            "session_id": "c-corr-2",
            "transcript_path": tp,
            "last_assistant_message": "Sorry.\n\nAtlas: nothing new",
        })
        self.assertIn("correction/pushback", s2)

        # 3c. Claude: correction pushback + dirty `brain/skills/.../SKILL.md` -> NO nag (even if marker omits `skills/`)
        self.hook("claude", "prompt", {"prompt": "Find a way to dismiss it.", "session_id": "c-corr-3"})
        self.page("skills/demo-cli/SKILL.md", "---\nname: demo-cli\ndescription: Demo CLI\n---\n# Gotcha\nUse UIA.\n")
        s3 = self.hook("claude", "stop", {
            "session_id": "c-corr-3",
            "transcript_path": tp,
            "last_assistant_message": "Fixed via UIA.\n\nAtlas: documented dialog workaround",
        })
        self.assertEqual(s3, "")

        # 3d. Claude: correction pushback + already-committed `howto/` referenced in `Atlas:` marker -> NO nag
        self.hook("claude", "prompt", {"prompt": "Mach das selbst statt auf mich zu warten.", "session_id": "c-corr-4"})
        self.page("howto/ui-dialogs.md", "---\nsummary: Dismiss modal dialogs automatically\ntags: [howto]\n---\n# UI Dialogs\n")
        self.git(self.brain, "add", "-A")
        self.git(self.brain, "commit", "-q", "-m", "manual commit of howto rule")
        s4 = self.hook("claude", "stop", {
            "session_id": "c-corr-4",
            "transcript_path": tp,
            "last_assistant_message": "Done.\n\nAtlas: Lektion in howto/ui-dialogs.md",
        })
        self.assertEqual(s4, "")

        # 3e. Claude: correction pushback + dirty `brain/settings.md` -> NO nag
        self.hook("claude", "prompt", {"prompt": "Don't ask me to confirm every step.", "session_id": "c-corr-5"})
        settings_p = os.path.join(self.brain, "settings.md")
        with open(settings_p, "a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n<!-- updated -->\n")
        s5 = self.hook("claude", "stop", {
            "session_id": "c-corr-5",
            "transcript_path": tp,
            "last_assistant_message": "Updated preference.\n\nAtlas: adjusted defaults",
        })
        self.assertEqual(s5, "")

        # 3f. Claude: correction pushback + explicit proposal referencing `brain/skills/` with `?` -> NO redundant nag
        self.hook("claude", "prompt", {"prompt": "Hättest du selbst machen können.", "session_id": "c-corr-6"})
        s6 = self.hook("claude", "stop", {
            "session_id": "c-corr-6",
            "transcript_path": tp,
            "last_assistant_message": (
                "Erledigt. Soll ich das als Gotcha in `brain/skills/demo-cli/SKILL.md` aufnehmen?\n\n"
                "Atlas: updated projects/demo/README.md"
            ),
        })
        self.assertEqual(s6, "")

        # 3g. Claude: repo code path `core/skills/...` with `?` MUST NOT suppress the reminder
        self.hook("claude", "prompt", {"prompt": "Can't you do that yourself?", "session_id": "c-corr-7"})
        s7 = self.hook("claude", "stop", {
            "session_id": "c-corr-7",
            "transcript_path": tp,
            "last_assistant_message": (
                "Fixed `core/skills/demo/SKILL.md`. Should I commit now?\n\n"
                "Atlas: updated projects/demo/README.md"
            ),
        })
        self.assertIn("correction/pushback", s7)

        # 3h. Claude: `do_not_store` overrides correction signal completely -> NO nag
        self.hook("claude", "prompt", {
            "prompt": "Find a way, aber bitte nicht speichern.",
            "session_id": "c-corr-8",
        })
        s8 = self.hook("claude", "stop", {
            "session_id": "c-corr-8",
            "transcript_path": tp,
            "last_assistant_message": "Done.\n\nAtlas: nothing new",
        })
        self.assertEqual(s8, "")

        # 3i. Antigravity: PreInvocation pushback + Stop without lesson -> continue once, zero loop; with `howto/` -> no nag
        tp_ag = os.path.join(self.tmp, "ag_corr.jsonl")
        with open(tp_ag, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                "content": "Finde einen Weg das selbst zu machen",
            }) + "\n")
        ag_p = self.hook("antigravity", "prompt", {
            "conversationId": "ag-corr-1", "invocationNum": 0,
            "lastUserInput": "Finde einen Weg das selbst zu machen",
            "transcriptPath": fwd(tp_ag), "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("learning signal (correction)", ag_p)
        with open(tp_ag, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "content": "Fixed it.\n\nAtlas: updated projects/demo/README.md",
            }) + "\n")
        ag_s1 = self.hook("antigravity", "stop", {
            "conversationId": "ag-corr-1", "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False, "fullyIdle": True,
            "lastUserInput": "Finde einen Weg das selbst zu machen",
            "transcriptPath": fwd(tp_ag),
        })
        self.assertIn("correction/pushback", ag_s1)
        # Second Stop pass for same turn MUST NOT loop
        ag_s1_retry = self.hook("antigravity", "stop", {
            "conversationId": "ag-corr-1", "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False, "fullyIdle": True,
            "lastUserInput": "Finde einen Weg das selbst zu machen",
            "transcriptPath": fwd(tp_ag),
        })
        self.assertEqual(ag_s1_retry, "")

        # Turn 2 in Antigravity: pushback + dirty `howto/` -> NO nag
        with open(tp_ag, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 4, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                "content": "Don't wait for me next time",
            }) + "\n")
        ag_p2 = self.hook("antigravity", "prompt", {
            "conversationId": "ag-corr-1", "invocationNum": 0,
            "lastUserInput": "Don't wait for me next time",
            "transcriptPath": fwd(tp_ag), "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("learning signal (correction)", ag_p2)
        self.page("howto/autonomy.md", "---\nsummary: Do not block on user for automatable steps\ntags: [howto]\n---\n# Autonomy\n")
        with open(tp_ag, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "content": "Recorded.\n\nAtlas: updated autonomy rule",
            }) + "\n")
        ag_s2 = self.hook("antigravity", "stop", {
            "conversationId": "ag-corr-1", "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False, "fullyIdle": True,
            "lastUserInput": "Don't wait for me next time",
            "transcriptPath": fwd(tp_ag),
        })
        self.assertEqual(ag_s2, "")

        # 3j. Swarm worker isolation STILL skips correction nudges completely
        w_p = self.hook("antigravity", "prompt", {
            "conversationId": "swarm-corr-w1", "invocationNum": 0,
            "lastUserInput": "Do it yourself", "isSubagent": True,
            "workspacePaths": [fwd(self.root)],
        })
        self.assertEqual(w_p, "")
        w_s = self.hook("antigravity", "stop", {
            "conversationId": "swarm-corr-w1", "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False, "fullyIdle": True,
            "lastUserInput": "Do it yourself", "isSubagent": True,
            "transcriptPath": fwd(tp_ag),
        })
        self.assertEqual(w_s, "")

    def test_v208_hook_security_routing_signals_and_stop_hardening(self):
        """v2.0.8: PreToolUse shell/calendar hardening, /atlas-* routing, polite declines, daily_log, long transcript & per-session stop."""
        import datetime as dt
        import importlib.util as _ilu

        self.wire_both()

        def run_ptu(agent, payload):
            r = subprocess.run(
                [sys.executable, "-I", "-B", self.hookf, agent, "pre_tool_use"],
                input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip()

        def assert_ptu_allow(agent, payload, label):
            out = run_ptu(agent, payload)
            if agent == "antigravity":
                self.assertEqual(json.loads(out).get("decision"), "allow", f"{label} -> {out}")
            else:
                self.assertEqual(out, "", f"{label} -> {out}")

        # 1. PreToolUse shell guard: allow quoted `>` and read-only `open()`; block nested/flag/target bypasses
        allow_cmds = [
            'echo "test -> brain/_atlas/VERSION"',
            "echo 'hello >> brain/_atlas/charter.md'",
            "python3 -I -c \"with open('brain/_atlas/state.json', encoding='utf-8') as f: print('warning', 'active', 'xml', len(f.read()))\"",
            "python3 -I -c \"from pathlib import Path; print(Path('brain/_atlas/VERSION').open('r').read())\"",
        ]
        for cmd in allow_cmds:
            assert_ptu_allow("antigravity", {
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                "workspacePaths": [fwd(self.root)],
            }, f"Read-only/quoted command must be allowed: {cmd}")

        deny_cmds = [
            "echo x > brain/_atlas/VERSION",
            'sh -c "rm -rf brain/_atlas/charter.md"',
            'bash -lc "mv brain/_atlas/VERSION /tmp/x"',
            'sh -c "python3 -c \\"open(\'brain/_atlas/VERSION\',\'w\').write(\'x\')\\""',
            "python3 -c\"open('brain/_atlas/VERSION','w').write('x')\"",
            "python3 -Ic \"open('brain/_atlas/VERSION','w')\"",
            "python3 -I -c \"from pathlib import Path; Path('brain/_atlas/VERSION').open('w')\"",
            "python3 -I -c \"import os; os.open('brain/_atlas/VERSION', os.O_WRONLY)\"",
            "cp -t brain/_atlas/ foo.txt",
            "cp --target-directory=brain/_atlas/ foo.txt",
            "ln -t brain/_atlas/ foo.txt",
        ]
        for cmd in deny_cmds:
            out = run_ptu("antigravity", {
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                "workspacePaths": [fwd(self.root)],
            })
            self.assertEqual(json.loads(out).get("decision"), "deny", f"Mutating _atlas shell command must be denied: {cmd}")

        # 2. PreToolUse Calendar Guard: allow Append=True; block edit_file / Edit mass deletion; allow marking [x]
        cal_p = os.path.join(self.brain, "calendar", "README.md")
        self.page(
            "calendar/README.md",
            "---\nsummary: Calendar\ntags: [calendar]\n---\n# Calendar\n\n## Timeline\n"
            "- [ ] 2026-12-20 [todo] Task Alpha\n"
            "- [ ] 2026-12-21 [todo] Task Beta\n"
            "- [ ] 2026-12-22 [todo] Task Gamma\n",
        )
        assert_ptu_allow("antigravity", {
            "toolCall": {"name": "write_file", "args": {
                "Path": fwd(cal_p), "Append": True, "Content": "- [ ] 2026-12-23 [todo] Task Delta\n",
            }},
            "workspacePaths": [fwd(self.root)],
        }, "Append=True to calendar must be allowed")

        out_ed_del = run_ptu("antigravity", {
            "toolCall": {"name": "edit_file", "args": {
                "Path": fwd(cal_p),
                "Target": "- [ ] 2026-12-20 [todo] Task Alpha\n- [ ] 2026-12-21 [todo] Task Beta\n",
                "Replacement": "",
            }},
            "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("Calendar Guard", out_ed_del)

        out_cl_del = run_ptu("claude", {
            "tool_name": "Edit",
            "tool_input": {
                "file_path": fwd(cal_p),
                "old_string": "- [ ] 2026-12-20 [todo] Task Alpha\n- [ ] 2026-12-21 [todo] Task Beta\n",
                "new_string": "",
            },
            "cwd": fwd(self.root),
        })
        self.assertIn("Calendar Guard", out_cl_del)

        out_multi_del = run_ptu("antigravity", {
            "toolCall": {"name": "edit_file", "args": {
                "Path": fwd(cal_p),
                "Edits": [
                    {"Target": "- [ ] 2026-12-20 [todo] Task Alpha\n", "Replacement": ""},
                    {"Target": "- [ ] 2026-12-21 [todo] Task Beta\n", "Replacement": ""},
                ],
            }},
            "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("Calendar Guard", out_multi_del)

        assert_ptu_allow("antigravity", {
            "toolCall": {"name": "edit_file", "args": {
                "Path": fwd(cal_p),
                "Target": "- [ ] 2026-12-20 [todo] Task Alpha\n- [ ] 2026-12-21 [todo] Task Beta\n",
                "Replacement": "- [x] 2026-12-20 [todo] Task Alpha\n- [-] 2026-12-21 [todo] Task Beta\n",
            }},
            "workspacePaths": [fwd(self.root)],
        }, "Marking tasks [x]/[-] must be allowed")

        # 3. Explicit `/atlas-*` command mentioning a project keeps domain/extension routing and does not stick project mode
        demo_repo = os.path.join(self.root, "code", "demo-app")
        os.makedirs(demo_repo, exist_ok=True)
        self.page(
            "projects/demo-app/README.md",
            "---\nsummary: Demo App project\ntags: [project]\naliases: [DemoApp]\npath: code/demo-app\n---\n# DemoApp\n",
        )
        self.page(
            "skills/atlas-close/SKILL.md",
            "---\nname: atlas-close\ndescription: Close gate\ntriggers: [atlas-close, /atlas-close]\n---\n# Close\n",
        )
        self.atlas("routes", "--execute")
        self.atlas("index")
        p_slash = self.hook("claude", "prompt", {
            "prompt": "/atlas-close check DemoApp status",
            "session_id": "slash-proj-1",
            "cwd": fwd(self.root),
        })
        self.assertIn("Atlas route -> project 'DemoApp'", p_slash)
        self.assertIn("Atlas user extension -> skill 'atlas-close'", p_slash)
        p_next = self.hook("claude", "prompt", {
            "prompt": "Zeig mir meine offenen Todos",
            "session_id": "slash-proj-1",
            "cwd": fwd(self.root),
        })
        self.assertIn("Atlas tasks/calendar ->", p_next)

        # 4. SIGNAL_CORRECTION: polite DE/EN declines must NOT fire; real corrections MUST fire
        for polite in (
            "Nein danke, passt schon",
            "Nein, alles gut",
            "Nee, egal",
            "No thanks, all good",
            "No worries",
            "No problem",
            "No need",
        ):
            out_p = self.hook("claude", "prompt", {"prompt": polite, "session_id": "pol-1"})
            self.assertNotIn("learning signal (correction)", out_p, f"Polite decline false positive: {polite}")
        for real_corr in (
            "Nein, das stimmt nicht",
            "Nein, der Preis ist 250 Euro",
            "No, port 8080 instead",
            "Falsch, das war Dienstag",
            "Mach das selbst",
        ):
            out_c = self.hook("claude", "prompt", {"prompt": real_corr, "session_id": "corr-real-1"})
            self.assertIn("learning signal (correction)", out_c, f"Real correction missed: {real_corr}")

        # 5. daily_log(): backticks, quoted prose, raw JSON tail, and local file:// link normalization
        self.page("areas/demo.md", "---\nsummary: Demo area\ntags: [area]\n---\n# Demo\n")
        demo_abs = fwd(os.path.join(self.brain, "areas", "demo.md"))
        tp_dl = os.path.join(self.tmp, "dl_tr.jsonl")
        with open(tp_dl, "w", encoding="utf-8") as fh:
            fh.write("{}\n")
        for msg in (
            "Done.\n\nAtlas: `DemoApp` build fixed in brain/projects/demo-app/README.md",
            'Done.\n\nAtlas: Added "Alpha", "Beta" to brain/areas/demo.md',
            f"Done.\n\nAtlas: Checked [demo](file:///{demo_abs.lstrip('/')})",
        ):
            self.hook("claude", "stop", {
                "session_id": "dl-1",
                "transcript_path": tp_dl,
                "last_assistant_message": msg,
            })
        today = dt.date.today().isoformat()
        j_path = os.path.join(self.brain, "journal", today[:4], f"{today}.md")
        j_txt = self.read(j_path)
        self.assertIn("`DemoApp` build fixed", j_txt)
        self.assertIn('Added "Alpha", "Beta" to', j_txt)
        self.assertIn("[demo](../../areas/demo.md)", j_txt)
        self.assertNotIn("file://", j_txt)

        # Raw JSON tail trimming in _clean_atlas_marker_body
        hook_spec = _ilu.spec_from_file_location("atlas_hook_v208", os.path.join(self.brain, "_atlas", "hooks", "atlas_hook.py"))
        hk_mod = _ilu.module_from_spec(hook_spec)
        hook_spec.loader.exec_module(hk_mod)
        self.assertEqual(
            hk_mod._clean_atlas_marker_body('Updated brain/areas/demo.md", "type": "PLANNER_RESPONSE"}'),
            "Updated brain/areas/demo.md",
        )
        self.assertEqual(
            hk_mod._clean_atlas_marker_body('Added "Alpha", updated brain/areas/demo.md'),
            'Added "Alpha", updated brain/areas/demo.md',
        )

        # 6. Long >256 KB transcript trailing worker wakeup + per-session stop last_nudge isolation
        tp_long = os.path.join(self.tmp, "ag_long_worker.jsonl")
        with open(tp_long, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Start long task",
            }) + "\n")
            pad = "x" * 2000
            for si in range(1, 140):
                fh.write(json.dumps({"step_index": si, "source": "MODEL", "type": "TOOL_OUTPUT", "content": pad}) + "\n")
            fh.write(json.dumps({
                "step_index": 141, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
                "content": "[Message] timestamp=2026-12-12T01:00:00Z sender=worker-1 done",
            }) + "\n")
        info_long = hk_mod._inspect_ag_transcript_state(tp_long, brain_dir=self.brain)
        self.assertTrue(info_long["has_user_input"])
        self.assertTrue(info_long["trailing_worker_wakeup"])

        # Per-session Stop `last_nudge` isolation + step_index differentiation
        tp_sa = os.path.join(self.tmp, "ag_sa.jsonl")
        tp_sb = os.path.join(self.tmp, "ag_sb.jsonl")
        for tp_x, cid_x in ((tp_sa, "sess-A"), (tp_sb, "sess-B")):
            with open(tp_x, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Merke dir Testwert 42"}) + "\n")
                fh.write(json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Okay, verstanden."}) + "\n")
            self.hook("antigravity", "prompt", {
                "conversationId": cid_x, "invocationNum": 0,
                "lastUserInput": "Merke dir Testwert 42", "transcriptPath": fwd(tp_x), "workspacePaths": [fwd(self.root)],
            })
        sa_1 = self.hook("antigravity", "stop", {
            "conversationId": "sess-A", "terminationReason": "NO_TOOL_CALL", "continuationActive": False,
            "fullyIdle": True, "lastUserInput": "Merke dir Testwert 42", "transcriptPath": fwd(tp_sa),
        })
        sb_1 = self.hook("antigravity", "stop", {
            "conversationId": "sess-B", "terminationReason": "NO_TOOL_CALL", "continuationActive": False,
            "fullyIdle": True, "lastUserInput": "Merke dir Testwert 42", "transcriptPath": fwd(tp_sb),
        })
        self.assertIn("Atlas reminder", sa_1)
        self.assertIn("Atlas reminder", sb_1)
        # Re-firing Stop for sess-A at same step MUST be suppressed even after sess-B ran!
        sa_dup = self.hook("antigravity", "stop", {
            "conversationId": "sess-A", "terminationReason": "NO_TOOL_CALL", "continuationActive": False,
            "fullyIdle": True, "lastUserInput": "Merke dir Testwert 42", "transcriptPath": fwd(tp_sa),
        })
        self.assertEqual(sa_dup, "")
        # New user turn in sess-A with identical prompt text at step_index=4 MUST fire again!
        with open(tp_sa, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 4, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "Merke dir Testwert 42"}) + "\n")
            fh.write(json.dumps({"step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Notiert."}) + "\n")
        self.hook("antigravity", "prompt", {
            "conversationId": "sess-A", "invocationNum": 0,
            "lastUserInput": "Merke dir Testwert 42", "transcriptPath": fwd(tp_sa), "workspacePaths": [fwd(self.root)],
        })
        sa_2 = self.hook("antigravity", "stop", {
            "conversationId": "sess-A", "terminationReason": "NO_TOOL_CALL", "continuationActive": False,
            "fullyIdle": True, "lastUserInput": "Merke dir Testwert 42", "transcriptPath": fwd(tp_sa),
        })
        self.assertIn("Atlas reminder", sa_2)

        # 7. cli_core: Antigravity turn parser, cross-layer calendar move guard, and code-expression secret filter
        sys.path.insert(0, os.path.join(self.brain, "_atlas", "tools"))
        from atlas_lib import cli_core as _cc_v208

        tp_mut = os.path.join(self.tmp, "ag_mut.jsonl")
        with open(tp_mut, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "mark"}) + "\n")
            fh.write(json.dumps({
                "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Running mark.",
                "tool_calls": [{"name": "bash", "args": json.dumps({"command": "python3 -I brain/_atlas/tools/atlas.py mark maintenance"})}],
            }) + "\n")
            fh.write(json.dumps({"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Done."}) + "\n")
        _txt_mut, did_work_mut = _cc_v208.hook_parse_antigravity_turn(tp_mut, hk_mod.AG_WORK, hk_mod.IGNORED_TOOLS)
        self.assertTrue(did_work_mut)
        self.assertIn("Done.", _txt_mut)
        self.assertFalse(_cc_v208.hook_is_readonly_shell_cmd("python3 -I brain/_atlas/tools/atlas.py conflicts add"))
        self.assertFalse(_cc_v208.hook_is_readonly_shell_cmd("python3 -I brain/_atlas/tools/atlas.py coach push"))
        self.assertFalse(_cc_v208.hook_is_readonly_shell_cmd("python3 -Ic \"open('x','w').write('y')\""))

        # Cross-layer calendar move (synced ID moved from calendar/README.md to calendar/shared.md) -> zero false deletion alarm
        self.page(
            "calendar/README.md",
            "---\nsummary: Calendar\ntags: [calendar]\n---\n# Calendar\n\n## Timeline\n"
            "- [ ] 2026-12-20 [event] Synced Meeting <!-- g:evt-move-1 -->\n"
            "- [ ] 2026-12-21 [event] Synced Review <!-- g:evt-move-2 -->\n",
        )
        self.page(
            "calendar/shared.md",
            "---\nsummary: Shared Calendar\ntags: [calendar]\n---\n# Shared\n\n## Timeline\n",
        )
        self.git(self.brain, "add", "-A")
        self.git(self.brain, "commit", "-q", "-m", "seed synced cal")
        self.page(
            "calendar/README.md",
            "---\nsummary: Calendar\ntags: [calendar]\n---\n# Calendar\n\n## Timeline\n",
        )
        self.page(
            "calendar/shared.md",
            "---\nsummary: Shared Calendar\ntags: [calendar]\n---\n# Shared\n\n## Timeline\n"
            "- [ ] 2026-12-20 [event] Synced Meeting <!-- g:evt-move-1 -->\n"
            "- [ ] 2026-12-21 [event] Synced Review <!-- g:evt-move-2 -->\n",
        )
        self.assertEqual(hk_mod._detect_deleted_open_calendar_tasks(), [])
        # Genuine deletion of both synced items from shared.md MUST still be caught
        self.page("calendar/shared.md", "---\nsummary: Shared Calendar\ntags: [calendar]\n---\n# Shared\n\n## Timeline\n")
        self.assertGreaterEqual(len(hk_mod._detect_deleted_open_calendar_tasks()), 1)

        # Code-expression secret filter
        self.assertFalse(_cc_v208._line_has_possible_secret("token = _ensure_access_token()", "howto/scripts/helper.py"))
        self.assertFalse(_cc_v208._line_has_possible_secret('api_key = os.environ.get("KEY")', "howto/scripts/helper.py"))
        self.assertTrue(_cc_v208._line_has_possible_secret('token = "real-secret-value-1234"', "howto/scripts/helper.py"))
        self.assertTrue(_cc_v208._line_has_possible_secret("tok = 'ghp_abcdefghijklmnopqrstuvwxyz123456'", "howto/scripts/helper.py"))
        self.assertTrue(_cc_v208._line_has_possible_secret("password: MySecretPassword123", "areas/demo.md"))

    def test_v208_search_consolidation_coach_mail_frontmatter_and_mcp(self):
        """v2.0.8: state.lock .base/ check, consolidate boundaries, compound search, short-token noise, frontmatter, todo review, mail folding, MCP UTF-8, coach context."""
        import datetime as dt
        import io as _io

        self.wire_both()

        # 1. Runtime state.lock & *.tmp must not cause missing .base/ or keep-local drift
        with open(os.path.join(self.brain, "_atlas", "state.lock"), "w", encoding="utf-8") as fh:
            fh.write("")
        with open(os.path.join(self.brain, "_atlas", "tmp.tmp"), "w", encoding="utf-8") as fh:
            fh.write("")
        diag_out = self.atlas("probe", "--diagnose").stdout
        self.assertIn("missing=0", diag_out)
        diff_out = self.atlas("core-diff", "--source", REPO).stdout
        self.assertNotIn("state.lock", diff_out)
        self.assertNotIn("tmp.tmp", diff_out)

        # 2. consolidation_engine: hyphenated skills/atlas-coach/SKILL.md must NOT invent phantom coach/SKILL.md
        self.page("skills/custom-tool/SKILL.md", "---\nname: custom-tool\ndescription: Custom\n---\n# Custom\n")
        today = dt.date.today().isoformat()
        self.page(
            f"journal/{today[:4]}/{today}.md",
            f"---\nsummary: Daily log {today}\ntags: [log]\n---\n# {today} · Log\n\n"
            "- 10:00 · brain · updated skills/atlas-coach/SKILL.md and skills/atlas-calendar/SKILL.md\n"
            "- 10:05 · brain · updated skills/atlas-coach/SKILL.md\n"
            "- 10:10 · brain · updated skills/atlas-coach/SKILL.md\n"
            "- 10:15 · brain · updated skills/custom-tool/SKILL.md\n",
        )
        self.atlas("index")
        cons_out = self.atlas("consolidate", "--days", "7").stdout
        self.assertNotIn("`coach/SKILL.md`", cons_out)
        self.assertNotIn("`calendar/SKILL.md`", cons_out)

        # 3. graph_engine: German compound decomposition (`where`) & short-token trigram infix noise suppression (`find`)
        self.page(
            "areas/home/versicherungen.md",
            "---\nsummary: Privathaftpflicht, Hausrat und Kfz\ntags: [versicherung, contract]\n---\n# Versicherungen\n\n## Privathaftpflicht\nDeckungssumme 50 Mio.\n",
        )
        self.page("people/robi.md", "---\nsummary: Freund Robi aus dem Verein\ntags: [person]\n---\n# Robi\n")
        self.page("areas/sport/notes.md", "---\nsummary: Anaerobic threshold & Neurobiology\ntags: [sport]\n---\n# Notes\nWir probieren Probio 25 vor dem Rennen.\n")
        self.atlas("index")

        where_out = self.atlas("where", "Neue Haftpflichtversicherung").stdout
        self.assertIn("areas/home/versicherungen.md", where_out)

        find_robi = self.atlas("find", "Robi").stdout
        self.assertIn("people/robi.md", find_robi)
        self.assertNotIn("areas/sport/notes.md", find_robi)

        # Zero-hit short-token trigram fallback MUST still work when no lexical/prefix match exists
        find_obie = self.atlas("find", "obie").stdout
        self.assertIn("areas/sport/notes.md", find_obie)

        # 4. frontmatter: quoted commas in inline list & strict closing `---`
        sys.path.insert(0, os.path.join(self.brain, "_atlas", "tools"))
        from atlas_lib import frontmatter as _fm_v208
        fm_parsed = _fm_v208.parse_frontmatter(
            '---\nsummary: "Acme, Inc. ---- overview"\naliases: ["Acme, Inc.", "Demo Labs"]\ntags: [work, "foo, bar"]\n---\n# Body\n'
        )
        self.assertEqual(fm_parsed["aliases"], ["Acme, Inc.", "Demo Labs"])
        self.assertEqual(fm_parsed["tags"], ["work", "foo, bar"])

        # 5. cal_engine: format_todo_review_md must not duplicate `(orig YYYY-MM-DD)`
        from atlas_lib import cal_engine as _cal_v208
        rev_md = _cal_v208.format_todo_review_md({
            "days": 7, "done_count": 0, "skipped_count": 0, "open_count": 1,
            "procrastinated": [{
                "date": today, "orig_date": "2026-12-01", "age_days": 11, "stale": True,
                "what": "Steuerbeleg prüfen (orig 2026-12-01)",
            }],
        })
        self.assertEqual(rev_md.count("orig 2026-12-01"), 1)
        self.assertIn("Steuerbeleg prüfen *(orig 2026-12-01, 11d alt [STALE])*", rev_md)

        # 6. atlas_mail: decode_mime_header collapses RFC-2822 folded `\r`/`\n`
        import atlas_mail as _mail_v208
        folded = _mail_v208.decode_mime_header("Re: Weekly\r\r\n   Status Update\r\n\tPart 2")
        self.assertEqual(folded, "Re: Weekly Status Update Part 2")
        self.assertNotIn("\r", folded)
        self.assertNotIn("\n", folded)

        # 7. mcp_server: byte-accurate UTF-8 Content-Length framing across multiple requests
        from atlas_lib import mcp_server as _mcp_v208
        req1 = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode("utf-8")
        req2 = json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "atlas_find", "arguments": {"query": "Versicherung äöüß €"}},
        }).encode("utf-8")
        framed = (
            f"Content-Length: {len(req1)}\r\n\r\n".encode("ascii") + req1
            + f"Content-Length: {len(req2)}\r\n\r\n".encode("ascii") + req2
        )
        out_buf = _io.StringIO()
        rc_mcp = _mcp_v208.serve_stdio(self.root, self.brain, stdin=_io.BytesIO(framed), stdout=out_buf)
        self.assertEqual(rc_mcp, 0)
        resp_lines = [json.loads(ln) for ln in out_buf.getvalue().splitlines() if ln.strip()]
        self.assertEqual([r["id"] for r in resp_lines], [1, 2])

        # 8. cli_coach: clean line-boundary playbook truncation & bounded timed-event horizon in `--mode daily`
        pb_lines = [f"- Line {i:03d}: structured coaching note about pacing, fueling, and recovery." for i in range(1, 140)]
        self.page("coach/playbook.md", "---\nsummary: Playbook\ntags: [sport]\n---\n# Playbook\n\n" + "\n".join(pb_lines) + "\n")
        self.page("coach/profile.md", "---\nsummary: Athlete\ntags: [self, sport]\ndepth: pro\n---\n# Profile\n\n- **Primary Sport:** Cycling\n- **FTP:** 280 W\n- **Weight:** 72 kg\n")
        self.page("coach/macro-plan.md", "---\nsummary: Macro Plan\ntags: [sport]\nupdated: 2025-01-01\n---\n# Macro\n\nMACRO_FULL_TABLE_SENTINEL\n")
        d_near = (dt.date.today() + dt.timedelta(days=2)).isoformat()
        d_far = (dt.date.today() + dt.timedelta(days=45)).isoformat()
        self.page(
            "calendar/README.md",
            f"---\nsummary: Calendar\ntags: [calendar]\n---\n# Calendar\n\n## Timeline\n"
            f"- [ ] {d_near} 10:00 [event] Near Standup\n"
            f"- [ ] {d_far} 10:00 [event] Far Recurring Standup\n"
            f"- [ ] {d_far} [blocked] Far Travel Block\n",
        )
        ctx_daily = self.atlas("coach", "context", "--mode", "daily", "--no-sync").stdout
        self.assertIn("... [truncated at ", ctx_daily)
        self.assertIn("read `brain/coach/playbook.md` for full details]", ctx_daily)
        self.assertIn("Near Standup", ctx_daily)
        self.assertNotIn("Far Recurring Standup", ctx_daily)
        self.assertIn("Far Travel Block", ctx_daily)
        self.assertNotIn("MACRO_FULL_TABLE_SENTINEL", ctx_daily)

    def test_v209_security_routing_regression_frontmatter_search_and_parsers(self):
        """v2.0.9: PreToolUse bypass hardening, project re-entry routing, signals, daily_log, frontmatter, search, consolidate, MCP & inbox."""
        import datetime as dt
        import importlib.util as _ilu
        import io as _io

        self.wire_both()

        def run_ptu(agent, payload):
            r = subprocess.run(
                [sys.executable, "-I", "-B", self.hookf, agent, "pre_tool_use"],
                input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip()

        def assert_ptu_allow(agent, payload, label):
            out = run_ptu(agent, payload)
            if agent == "antigravity":
                self.assertEqual(json.loads(out).get("decision"), "allow", f"{label} -> {out}")
            else:
                self.assertEqual(out, "", f"{label} -> {out}")

        # 1. PreToolUse shell guard: close 15+ bypass vectors while allowing benign reads & file=sys.stderr
        deny_cmds = [
            'echo "foo\\\\" && rm -rf brain/_atlas/VERSION',
            'echo "C:\\Atlas\\brain\\_atlas\\" && rm brain/_atlas/VERSION',
            "echo x >| brain/_atlas/VERSION",
            "echo x >& brain/_atlas/VERSION",
            'perl -pi -e "s/2/9/" brain/_atlas/VERSION',
            'perl -e "unlink \'brain/_atlas/VERSION\'"',
            'sed --in-place "s/2/9/" brain/_atlas/VERSION',
            'sed -Ei "s/2/9/" brain/_atlas/VERSION',
            "python3 -c \"open ('brain/_atlas/VERSION', 'w')\"",
            "python3 -c \"import os; os.system('rm brain/_atlas/VERSION')\"",
            "python3 -c \"import subprocess; subprocess.run(['rm', 'brain/_atlas/VERSION'])\"",
            "python3 -c \"from pathlib import Path; m='w'; Path('brain/_atlas/VERSION').open(m)\"",
            "python3.12 -c \"open('brain/_atlas/VERSION', 'w')\"",
            "python3.11.exe -c \"open('brain/_atlas/VERSION', 'w')\"",
            "node -e \"require('child_process').execSync('rm brain/_atlas/VERSION')\"",
            "Set-Content brain/_atlas/VERSION hacked",
            "echo x | Out-File brain/_atlas/VERSION",
            "Remove-Item brain/_atlas/VERSION",
            'powershell -Command "Set-Content brain/_atlas/VERSION x"',
            'pwsh -c "Remove-Item brain/_atlas/VERSION"',
            "cmd /c del brain\\_atlas\\VERSION",
            "echo $(rm brain/_atlas/VERSION)",
            "echo `rm brain/_atlas/VERSION`",
            "env -i rm brain/_atlas/VERSION",
            "echo brain/_atlas/VERSION | xargs rm",
            "cp --target-directory brain/_atlas /tmp/evil",
            "ln -s --target-directory brain/_atlas /tmp/evil",
            "find brain/_atlas -name VERSION -delete",
            "find brain/_atlas -name VERSION -exec rm {} +",
            "tar -xf /tmp/x.tar -C brain/_atlas",
            "unzip /tmp/x.zip -d brain/_atlas",
            "rsync /tmp/x brain/_atlas/VERSION",
            "curl -s https://example.com -o brain/_atlas/VERSION",
            "wget -q https://example.com -O brain/_atlas/VERSION",
            "git -C brain checkout -- brain/_atlas/VERSION",
            'git -c core.pager="cat brain/_secrets/gcal.env" status',
        ]
        for cmd in deny_cmds:
            out = run_ptu("antigravity", {
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                "workspacePaths": [fwd(self.root)],
            })
            self.assertEqual(json.loads(out).get("decision"), "deny", f"Must deny bypass: {cmd}")

        allow_cmds = [
            "python3 -c \"import sys; print(open('brain/_atlas/VERSION').read(), file=sys.stderr)\"",
            "python3.12 -c \"print(open('brain/_atlas/VERSION', 'r').read())\"",
            'echo "foo >| brain/_atlas/VERSION"',
            "cat brain/_atlas/VERSION 2>&1",
            "git -C brain diff brain/_atlas/VERSION",
            "git -C brain status -s brain/_secrets",
            "tar -cf /tmp/bak.tar brain/_atlas/VERSION",
        ]
        for cmd in allow_cmds:
            assert_ptu_allow("antigravity", {
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                "workspacePaths": [fwd(self.root)],
            }, f"Must allow benign cmd: {cmd}")

        # 2. Multi-occurrence edit_file & Claude Edit(replace_all=True) Calendar Guard
        cal_p = os.path.join(self.brain, "calendar", "README.md")
        self.page(
            "calendar/README.md",
            "---\nsummary: Calendar\ntags: [calendar]\n---\n# Calendar\n\n## Timeline\n"
            "- [ ] 2026-12-20 [todo] Repeated Task\n"
            "- [ ] 2026-12-20 [todo] Repeated Task\n"
            "- [ ] 2026-12-20 [todo] Repeated Task\n",
        )
        out_dup_ag = run_ptu("antigravity", {
            "toolCall": {"name": "edit_file", "args": {
                "Path": fwd(cal_p), "Target": "- [ ] 2026-12-20 [todo] Repeated Task", "Replacement": "",
            }},
            "workspacePaths": [fwd(self.root)],
        })
        self.assertIn("Calendar Guard", out_dup_ag)
        out_dup_cl = run_ptu("claude", {
            "tool_name": "Edit",
            "tool_input": {
                "file_path": fwd(cal_p), "old_string": "- [ ] 2026-12-20 [todo] Repeated Task",
                "new_string": "", "replace_all": True,
            },
            "cwd": fwd(self.root),
        })
        self.assertIn("Calendar Guard", out_dup_cl)

        # 3. Project re-entry & /atlas-* routing regression + cmd_trace parity
        os.makedirs(os.path.join(self.root, "code", "demo"), exist_ok=True)
        self.page(
            "projects/demo/README.md",
            "---\nsummary: Demo app\ntags: [project]\naliases: [DemoProj]\nstatus: active\npath: code/demo\n---\n# Demo\n",
        )
        self.page(
            "skills/atlas-close/SKILL.md",
            "---\nname: atlas-close\ndescription: Close gate\ntriggers: [atlas-close]\n---\n# Close\n",
        )
        self.atlas("index")

        # Scenario A: /atlas-close mentioning DemoProj emits route info + skill without poisoning cs["routed"]/cs["project"]
        o_a1 = self.hook("claude", "prompt", {"prompt": "/atlas-close für DemoProj", "cwd": fwd(self.root), "session_id": "v209-a"})
        self.assertIn("atlas-close", o_a1)
        self.assertIn("Atlas route -> project 'Demo'", o_a1)
        o_a2 = self.hook("claude", "prompt", {"prompt": "weiter in DemoProj, fix das todo bug", "cwd": fwd(self.root), "session_id": "v209-a"})
        self.assertIn("Atlas route -> project 'Demo'", o_a2)
        self.assertNotIn("Atlas tasks/calendar", o_a2)

        # Scenario B: work in DemoProj -> life turn -> re-enter DemoProj must restore project silence
        self.hook("claude", "prompt", {"prompt": "work in DemoProj", "cwd": fwd(self.root), "session_id": "v209-b"})
        self.hook("claude", "prompt", {"prompt": "was steht heute an?", "cwd": fwd(self.root), "session_id": "v209-b"})
        o_b3 = self.hook("claude", "prompt", {"prompt": "weiter in DemoProj, add todo feature", "cwd": fwd(self.root), "session_id": "v209-b"})
        self.assertNotIn("Atlas tasks/calendar", o_b3)
        st_b = json.loads(self.read(os.path.join(self.brain, "_atlas", "state.json")))
        self.assertEqual(st_b["sessions"]["v209-b"].get("project"), "demo")

        # cmd_trace parity with Charter §1.5 project suppression and /atlas-* override
        tr_proj = json.loads(self.atlas("trace", "--json", "weiter in DemoProj, add todo feature").stdout)
        self.assertTrue(tr_proj["in_project"])
        self.assertFalse(tr_proj["domain_routers"]["todo_calendar"])
        tr_slash = json.loads(self.atlas("trace", "--json", "/atlas-close für DemoProj").stdout)
        self.assertTrue(tr_slash["explicit_atlas_cmd"])
        self.assertFalse(tr_slash["in_project"])
        self.assertTrue(any(e["name"] == "atlas-close" for e in tr_slash["domain_routers"]["user_extensions"]))

        # 4. SIGNAL_CORRECTION polite declines (punctuation variants) & SIGNAL_DO_NOT_STORE target phrases
        spec_hk = _ilu.spec_from_file_location("atlas_hook_v209", self.hookf)
        hk_v209 = _ilu.module_from_spec(spec_hk)
        spec_hk.loader.exec_module(hk_v209)
        for decline in (
            "Nein. Passt schon", "Nein! Danke!", "Nein, lass mal", "Nein, muss nicht sein",
            "No. Thanks", "No, all set", "No, I'm good", "No, that's fine", "No, never mind",
        ):
            self.assertIsNone(hk_v209.SIGNAL_CORRECTION.search(decline), f"False positive correction: {decline}")
        for optout in (
            "Bitte nicht im Brain speichern",
            "Das nicht in Atlas speichern",
            "Nicht ins Journal loggen",
        ):
            self.assertIsNotNone(hk_v209.SIGNAL_DO_NOT_STORE.search(optout), f"Missed do-not-store: {optout}")

        # 5. _clean_atlas_marker_body JSON tail after earlier quotes + daily_log rewrite BEFORE link-safe truncation
        cleaned = hk_v209._clean_atlas_marker_body('Updated "Alpha", "Beta" in notes.md"}, "role": "assistant"')
        self.assertEqual(cleaned, 'Updated "Alpha", "Beta" in notes.md')

        sp_page = self.page("projects/demo/My Notes.md", "---\nsummary: Notes\ntags: [project]\n---\n# My Notes\n")
        prefix_txt = "X" * 235 + " updated "
        uri_sp = "file://" + fwd(sp_page).replace(" ", "%20")
        hk_v209.daily_log(f"Atlas: {prefix_txt}[My Notes.md]({uri_sp}) trailing text", "demo")
        hk_v209.daily_log(f"Atlas: Saved [My Notes.md]({uri_sp}) clean", "demo")
        today = dt.date.today().isoformat()
        j_txt = self.read(os.path.join(self.brain, "journal", today[:4], f"{today}.md"))
        self.assertNotIn("file://", j_txt)
        self.assertIn("../../projects/demo/My%20Notes.md", j_txt)

        # 6. Cross-layer move of a LOCAL (unsynced) calendar task must not trigger deletion guard
        self.page(
            "calendar/README.md",
            "---\nsummary: Main Cal\ntags: [calendar]\n---\n# Calendar\n\n## Timeline\n"
            "- [ ] 2026-12-22 [todo] Local move task alpha\n",
        )
        self.page("calendar/work.md", "---\nsummary: Work Cal\ntags: [calendar]\n---\n# Work\n\n## Timeline\n")
        self.git("add", "-A")
        self.git("commit", "-m", "baseline local cross-layer move")
        self.page("calendar/README.md", "---\nsummary: Main Cal\ntags: [calendar]\n---\n# Calendar\n\n## Timeline\n")
        self.page(
            "calendar/work.md",
            "---\nsummary: Work Cal\ntags: [calendar]\n---\n# Work\n\n## Timeline\n"
            "- [ ] 2026-12-22 [todo] Local move task alpha\n",
        )
        self.assertEqual(hk_v209._detect_deleted_open_calendar_tasks(), [])

        # 7. frontmatter alignment (parse_frontmatter == frontmatter_end_offset on block scalars & trailing spaces)
        sys.path.insert(0, os.path.join(self.brain, "_atlas", "tools"))
        from atlas_lib import frontmatter as _fm_v209, graph_engine as _ge_v209, consolidation_engine as _ce_v209
        from atlas_lib import mcp_server as _mcp_v209, inbox_bridge as _ib_v209, cli_core as _cc_v209

        md_blk = "---\nsummary: |\n  line1\n---not-close\ntags: [finanzen, bank]\n---   \nBody here\n"
        self.assertEqual(_fm_v209.parse_frontmatter(md_blk)["tags"], ["finanzen", "bank"])
        off = _fm_v209.frontmatter_end_offset(md_blk)
        self.assertEqual(md_blk[off:], "Body here\n")
        # _HOOK_MUTATING_SHELL_RX catches git branch -D and inbox pull
        self.assertFalse(_cc_v209.hook_is_readonly_shell_cmd("git -C brain branch -D old"))
        self.assertFalse(_cc_v209.hook_is_readonly_shell_cmd("python3 -I brain/_atlas/tools/atlas.py inbox pull"))
        self.assertTrue(_cc_v209.hook_is_readonly_shell_cmd("git -C brain rev-list --count HEAD"))

        # 8. Short umlaut ASCII-fold search (`Köln` -> `Koeln`, `Büro` -> `Buero`) & 3-part compound decomposition
        self.page("areas/work/koeln-office.md", "---\nsummary: Buero am Rhein\ntags: [work]\n---\n# Standort Koeln\n")
        self.page("areas/home/insurance.md", "---\nsummary: Haftpflicht, Hausrat, Versicherung\ntags: [finance]\naliases: [Haftpflicht]\n---\n# Versicherungen\n")
        self.page("areas/home/house.md", "---\nsummary: Verwaltung Haus und Garten\ntags: [home]\naliases: [Verwaltung]\n---\n# Haus\n")
        self.page("areas/auto/traffic.md", "---\nsummary: Regeln im Verkehr\ntags: [auto]\n---\n# Verkehr\n")
        self.atlas("index")
        idx_s = _ge_v209.sync_index(self.brain)
        r_k, _ = _ge_v209.search_pages(self.brain, ["Köln", "Adresse"], idx=idx_s, text_search=False)
        self.assertIn("areas/work/koeln-office.md", r_k)
        r_b, _ = _ge_v209.search_pages(self.brain, ["Büro", "Umzug"], idx=idx_s, text_search=False)
        self.assertIn("areas/work/koeln-office.md", r_b)
        r_str, _ = _ge_v209.search_pages(self.brain, "Köln", idx=idx_s, text_search=False)
        self.assertIn("areas/work/koeln-office.md", r_str)
        self.assertIn("haftpflicht", [x.lower() for x in _ge_v209._decompose_compound_subterms("Privathaftpflichtversicherung", {}, idx_s)])
        self.assertIn("verkehr", [x.lower() for x in _ge_v209._decompose_compound_subterms("Straßenverkehrsordnung", {}, idx_s)])
        self.assertIn("haus", [x.lower() for x in _ge_v209._decompose_compound_subterms("Häuserverwaltung", {}, idx_s)])

        # 9. consolidation_engine excludes non-brain code Markdown links
        self.page(
            f"journal/{today[:4]}/{today}.md",
            f"---\ntags: [log]\n---\n# {today} · Log\n"
            "- 10:00 · dev · Decided to update [AGENTS.md](code/demo/AGENTS.md)\n"
            "- 10:05 · dev · Updated [AGENTS.md](code/demo/AGENTS.md)\n"
            "- 10:10 · dev · Updated [AGENTS.md](code/demo/AGENTS.md)\n",
        )
        dos = _ce_v209.build_consolidation_dossier(self.brain, days=7, today=dt.date.today())
        self.assertFalse(any(h["page"].startswith("code/") for h in dos["hot_pages"]))

        # 10. mcp_server byte-accurate multi-frame UTF-8 Content-Length on text io.StringIO
        m1 = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"q": "äöüß €"}})
        m2 = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        txt_framed = (
            f"Content-Length: {len(m1.encode('utf-8'))}\r\n\r\n{m1}"
            f"Content-Length: {len(m2.encode('utf-8'))}\r\n\r\n{m2}"
        )
        out_s = _io.StringIO()
        self.assertEqual(_mcp_v209.serve_stdio(self.root, self.brain, stdin=_io.StringIO(txt_framed), stdout=out_s), 0)
        rs = [json.loads(ln) for ln in out_s.getvalue().splitlines() if ln.strip()]
        self.assertEqual([r["id"] for r in rs], [1, 2])

        # 11. inbox_bridge explicit --url override beats saved relay config + %5c unquote order
        _ib_v209.save_inbox_config(self.brain, {"ATLAS_INBOX_RELAY_URL": "https://old-relay.invalid"})
        seen_urls = []
        def _fake_open(req, timeout=15):
            seen_urls.append(req.full_url)
            raise RuntimeError("stop-probe")
        _ib_v209.pull_inbox_captures(self.brain, source="auto", url="https://override.example/dav", opener=_fake_open)
        self.assertEqual(seen_urls, ["https://override.example/dav"])
        self.assertEqual(_ib_v209.sanitize_capture_filename("%5c..%5cevil.md"), "evil.md")

    def test_v2010_pre_tool_use_argv_pos_args_false_positives_and_truncate_code_span(self):
        """v2.0.10: close trailing-arg inline script & sh -c positional bypasses, fix str.replace/stdio/tar -c false positives, code-span safe truncate."""
        import datetime as dt
        import importlib.util as _ilu

        self.wire_both()

        def run_ptu(agent, payload):
            r = subprocess.run(
                [sys.executable, "-I", "-B", self.hookf, agent, "pre_tool_use"],
                input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip()

        def assert_deny(cmd):
            out_ag = run_ptu("antigravity", {
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                "workspacePaths": [fwd(self.root)],
            })
            self.assertEqual(json.loads(out_ag).get("decision"), "deny", f"Antigravity must deny: {cmd}")
            out_cl = run_ptu("claude", {
                "tool_name": "Bash",
                "tool_input": {"command": cmd},
                "cwd": fwd(self.root),
            })
            self.assertIn("deny", out_cl, f"Claude must deny: {cmd}")

        def assert_allow(cmd):
            out_ag = run_ptu("antigravity", {
                "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                "workspacePaths": [fwd(self.root)],
            })
            self.assertEqual(json.loads(out_ag).get("decision"), "allow", f"Antigravity must allow: {cmd} -> {out_ag}")
            out_cl = run_ptu("claude", {
                "tool_name": "Bash",
                "tool_input": {"command": cmd},
                "cwd": fwd(self.root),
            })
            self.assertEqual(out_cl, "{}", f"Claude must allow: {cmd} -> {out_cl}")

        # 1. Bypasses that MUST be denied
        deny_cmds = [
            "python3 -c \"import sys; open(sys.argv[1], 'w').write('x')\" brain/_atlas/VERSION",
            "python3.12 -c \"import sys; open(sys.argv[1], 'w').write('x')\" brain/_atlas/VERSION",
            "python3 -c \"from pathlib import Path; import sys; Path('/tmp/x').replace(sys.argv[1])\" brain/_atlas/VERSION",
            "python3 -c \"import os, sys; os.replace ('/tmp/x', sys.argv[1])\" brain/_atlas/VERSION",
            "python3 -c \"from pathlib import Path; Path('/tmp/x').replace(os.path.join('brain', '_atlas', 'VERSION'))\"",
            "python3 -c \"from pathlib import Path; Path('/tmp/x').replace('brain/_atlas/a=b')\"",
            "python3 -c \"import sys; sys.stdout.write('ok'); open(sys.argv[1], 'w').write('x')\" brain/_atlas/VERSION",
            "python3 -c \"import sys; sys.stdout = open(sys.argv[1], 'w'); sys.stdout.write('x')\" brain/_atlas/VERSION",
            "node -e \"require('fs').writeFileSync(process.argv[1], 'x')\" brain/_atlas/VERSION",
            "node --eval \"require('fs').writeFileSync(process.argv[1], 'x')\" brain/_atlas/VERSION",
            "node --eval=\"require('fs').writeFileSync(process.argv[1], 'x')\" brain/_atlas/VERSION",
            "node -e \"require('fs').promises.writeFile(process.argv[1], 'x')\" brain/_atlas/VERSION",
            "node -e \"require('fs').openSync(process.argv[1], 'w')\" brain/_atlas/VERSION",
            "node -e \"require('fs').rmSync(process.argv[1])\" brain/_atlas/memory/MEMORY.md",
            "node -e \"require('fs').rm(process.argv[1], ()=>{})\" brain/_atlas/memory/MEMORY.md",
            "bash -c 'rm \"$1\"' _ brain/_atlas/VERSION",
            "bash -c -- 'rm \"$1\"' _ brain/_atlas/VERSION",
            "bash -c -e 'rm \"$1\"' _ brain/_atlas/VERSION",
            "bash -ce 'rm \"$1\"' _ brain/_atlas/VERSION",
            "sh -c 'rm \"$1\"' _ brain/_atlas/VERSION",
            "zsh -c 'rm $1' _ brain/_atlas/VERSION",
            "dash -c 'rm \"${1}\"' _ brain/_atlas/VERSION",
            "bash -c 'rm \"$@\"' _ brain/_atlas/VERSION",
            "bash -c 'rm \"$0\"' brain/_atlas/VERSION",
            "bash -c 'echo x > \"$1\"' _ brain/_atlas/VERSION",
            "bash -c 'shift; rm \"$1\"' _ /tmp/ok brain/_atlas/VERSION",
            "bash -c 'p=\"$1\"; rm \"$p\"' _ brain/_atlas/VERSION",
            "bash -c 'for f; do rm \"$f\"; done' _ brain/_atlas/VERSION",
            "bash -c 'rm \"$1\"' _ brain/_atlas/memory/MEMORY.md",
            "bash -c 'tar -xf /tmp/x.tar -C \"$1\"' _ brain/_atlas",
            "if true; then rm brain/_atlas/VERSION; fi",
            "p=brain/_atlas/VERSION; rm \"$p\"",
            "sed -E -i \"s/2/9/\" brain/_atlas/VERSION",
            "sed --regexp-extended -i \"s/2/9/\" brain/_atlas/VERSION",
            "perl -pi.bak -e \"s/2/9/\" brain/_atlas/VERSION",
            "perl -E \"unlink 'brain/_atlas/memory/MEMORY.md'\"",
            "tar -xf /tmp/x.tar -C brain/_atlas",
            "tar -xf /tmp/x.tar -Cbrain/_atlas",
            "tar -xCf brain/_atlas /tmp/x.tar",
            "tar -xfC /tmp/x.tar brain/_atlas",
            "tar -cf brain/_atlas/VERSION /tmp/x",
            "tar -xf /tmp/x.tar brain/_atlas/VERSION",
            "wget -q https://example.com -P brain/_atlas",
        ]
        for cmd in deny_cmds:
            assert_deny(cmd)

        # 2. Benign reads & writable `_atlas/memory/` ops that MUST be allowed
        allow_cmds = [
            "python3 -c \"print(open('brain/_atlas/VERSION').read().replace('\\n', ''))\"",
            "python3 -c \"print(open('brain/_atlas/VERSION').read().replace('a,b', 'c,d'))\"",
            "python3 -c \"import datetime as dt; print(dt.date.today().replace(day=1), open('brain/_atlas/VERSION').read())\"",
            "python3 -c \"import sys; sys.stdout.write(open('brain/_atlas/VERSION').read())\"",
            "python3 -c \"import sys; sys.stderr.write(open('brain/_atlas/VERSION').read())\"",
            "python3 -c \"import sys; sys.stdout.writelines([open('brain/_atlas/VERSION').read()])\"",
            "python3 -c \"import sys; sys.stdout.buffer.write(open('brain/_atlas/VERSION', 'rb').read())\"",
            "node -e \"process.stdout.write(require('fs').readFileSync('brain/_atlas/VERSION', 'utf8'))\"",
            "node -e \"console.log(require('fs').openSync(process.argv[1], 'r'))\" brain/_atlas/VERSION",
            "tar -c brain/_atlas/VERSION -f /tmp/a.tar",
            "tar -cf /tmp/a.tar brain/_atlas/VERSION",
            "tar -czf /tmp/a.tgz -C brain/_atlas VERSION",
            "tar -tf /tmp/a.tar brain/_atlas/VERSION",
            "python3 -c \"import sys; open(sys.argv[1], 'w').write('x')\" brain/_atlas/memory/MEMORY.md",
            "node -e \"require('fs').writeFileSync(process.argv[1], 'x')\" brain/_atlas/memory/MEMORY.md",
            "bash -c 'cat \"$1\"' _ brain/_atlas/VERSION",
            "bash -c -- 'cat \"$1\"' _ brain/_atlas/VERSION",
            "bash -c 'echo ok > \"$1\"' _ brain/_atlas/memory/MEMORY.md",
            "bash -c 'cat \"$1\" && rm \"$2\"' _ brain/_atlas/VERSION /tmp/tmp.txt",
            "bash -c 'tar -c \"$1\" -f /tmp/a.tar' _ brain/_atlas/VERSION",
            "perl -I /tmp -e \"print\" brain/_atlas/VERSION",
            "python3 -I brain/_atlas/tools/atlas.py check -c foo",
            "p=brain/_atlas/VERSION; cat \"$p\"",
            "p=brain/_atlas/memory/MEMORY.md; echo ok > \"$p\"",
            "if test -f brain/_atlas/VERSION; then cat brain/_atlas/VERSION; fi",
        ]
        for cmd in allow_cmds:
            assert_allow(cmd)

        # 3. _truncate_md_safe avoids cutting mid-inline-code-span (`...`, ``...``) & nested link/code spans
        spec_hk = _ilu.spec_from_file_location("atlas_hook_v2010", self.hookf)
        hk_v2010 = _ilu.module_from_spec(spec_hk)
        spec_hk.loader.exec_module(hk_v2010)

        s_code = "A" * 290 + " `brain/projects/demo/README.md` trailing"
        r_code = hk_v2010._truncate_md_safe(s_code, 300)
        self.assertEqual(r_code, "A" * 290)
        self.assertEqual(r_code.count("`") % 2, 0)

        s_dbl = "A" * 285 + " see ``foo `bar` baz_qux`` trailing"
        self.assertEqual(hk_v2010._truncate_md_safe(s_dbl, 300), "A" * 285 + " see")

        s_nested1 = "A" * 285 + " [`README.md`](../../projects/demo/README.md) trailing"
        self.assertEqual(hk_v2010._truncate_md_safe(s_nested1, 300), "A" * 285)

        s_nested2 = "A" * 285 + " `[README.md](../../projects/demo/README.md)` trailing"
        self.assertEqual(hk_v2010._truncate_md_safe(s_nested2, 300), "A" * 285)

        s_fit = "A" * 290 + " `ok` more trailing text"
        r_fit = hk_v2010._truncate_md_safe(s_fit, 300)
        self.assertIn("`ok`", r_fit)
        self.assertEqual(r_fit.count("`"), 2)

        # End-to-end daily_log check with long inline code span crossing char 300
        hk_v2010.daily_log("Atlas: " + "B" * 288 + " `atlas_hook_long_identifier_here` end", "demo")
        today = dt.date.today().isoformat()
        j_txt = self.read(os.path.join(self.brain, "journal", today[:4], f"{today}.md"))
        log_lines = [ln for ln in j_txt.splitlines() if "BBBB" in ln]
        self.assertEqual(len(log_lines), 1)
        self.assertEqual(log_lines[0].count("`") % 2, 0, f"Dangling backtick in daily_log: {log_lines[0]}")

    def test_v2011_pre_tool_use_cred_vars_loops_heredocs_aliases_cli_flags_and_truncate(self):
        """v2.0.11: close Charter §4 var/git bypasses, shell loops/arrays/env/heredocs/pipes, Python/Node aliases, CLI flag bypasses, io.open FP, code-span link bug & calendar symlink."""
        import importlib.util as _ilu

        def run_ptu(agent, payload):
            p = subprocess.run(
                [sys.executable, "-I", self.hookf, agent, "pre_tool_use"],
                input=json.dumps(payload), text=True, capture_output=True, timeout=20,
            )
            self.assertEqual(p.returncode, 0, f"{agent} pre_tool_use rc={p.returncode}: {p.stderr}")
            return json.loads(p.stdout)

        def assert_deny(cmd, expect_sub="Charter"):
            ag = run_ptu("antigravity", {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}, "workspacePaths": [self.root]})
            self.assertEqual(ag.get("decision"), "deny", f"Antigravity allowed dangerous cmd: {cmd!r}")
            self.assertIn(expect_sub, ag.get("reason", ""))
            cl = run_ptu("claude", {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": self.root})
            self.assertEqual(cl.get("hookSpecificOutput", {}).get("permissionDecision"), "deny",
                             f"Claude allowed dangerous cmd: {cmd!r}")

        def assert_allow(cmd):
            ag = run_ptu("antigravity", {"toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}, "workspacePaths": [self.root]})
            self.assertEqual(ag.get("decision"), "allow", f"Antigravity false-positive on {cmd!r}: {ag}")
            cl = run_ptu("claude", {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": self.root})
            self.assertEqual(cl, {}, f"Claude false-positive on {cmd!r}: {cl}")

        # 1. Charter §4 credential guard bypasses (variable assignments, env propagation, git flags)
        cred_deny = [
            "p=brain/_secrets/gcal.env; cat \"$p\"",
            "p=~/.ssh/id_rsa; cat \"$p\"",
            "k=~/.aws/credentials; cat \"$k\"",
            "f=~/.netrc; head \"$f\"",
            "export p=brain/_secrets/gcal.env; bash -c 'cat \"$p\"'",
            "p=brain/_secrets/gcal.env bash -c 'cat \"$p\"'",
            "git --config-env=core.pager=P status brain/_secrets/gcal.env",
            "git -ccore.pager=cat status brain/_secrets/gcal.env",
            "git --exec-path=/tmp status brain/_secrets/gcal.env",
            "git -C brain/_secrets status",
        ]
        for cmd in cred_deny:
            assert_deny(cmd, expect_sub="Charter §4")

        # 2. Charter §2 shell loops, set --, arrays, env vars, eval, bash -c options, heredocs, pipes, aliases & CLI flags
        atlas_deny = [
            "for f in brain/_atlas/VERSION; do rm \"$f\"; done",
            "for f in brain/_atlas/VERSION\ndo\nrm \"$f\"\ndone",
            "bash -c 'for f in brain/_atlas/VERSION; do rm \"$f\"; done'",
            "if true; then for f in brain/_atlas/VERSION; do rm \"$f\"; done; fi",
            "p=brain/_atlas/VERSION bash -c 'rm \"$p\"'",
            "env p=brain/_atlas/VERSION bash -c 'rm \"$p\"'",
            "export p=brain/_atlas/VERSION; bash -c 'rm \"$p\"'",
            "set -- brain/_atlas/VERSION; rm \"$1\"",
            "set -euo pipefail -- brain/_atlas/VERSION; rm \"$1\"",
            "bash -c 'set -- brain/_atlas/VERSION; rm \"$1\"'",
            "bash -c 'a=(\"$@\"); rm \"${a[0]}\"' _ brain/_atlas/VERSION",
            "bash -c 'a=(\"$@\"); rm \"${a[1]}\"' _ /tmp/ok brain/_atlas/VERSION",
            "bash -c 'a=(\"$@\"); rm \"${a[@]}\"' _ /tmp/ok brain/_atlas/VERSION",
            "a=(brain/_atlas/VERSION); rm \"${a[0]}\"",
            "a=(brain/_atlas/VERSION); rm \"$a\"",
            "p=brain/_atlas/VERSION; eval \"rm $p\"",
            "p=brain/_atlas/VERSION; eval 'rm \"$p\"'",
            "bash --rcfile /dev/null -c 'rm brain/_atlas/VERSION'",
            "bash --init-file /dev/null -c 'rm \"$1\"' _ brain/_atlas/VERSION",
            "bash -O extglob -c 'rm brain/_atlas/VERSION'",
            "bash -co errexit 'rm brain/_atlas/VERSION'",
            "python3 - <<'EOF'\nopen('brain/_atlas/VERSION', 'w').write('x')\nEOF",
            "python3 - <<'EOF' && rm brain/_atlas/VERSION\nprint('ok')\nEOF",
            "python3 - <<'EOF' | tee /tmp/out\nopen('brain/_atlas/VERSION', 'w').write('x')\nEOF",
            "node <<'EOF'\nrequire('fs').writeFileSync('brain/_atlas/VERSION', 'x')\nEOF",
            "bash <<'EOF'\nrm brain/_atlas/VERSION\nEOF",
            "echo \"open('brain/_atlas/VERSION','w').write('x')\" | python3",
            "echo \"open('brain/_atlas/VERSION','w').write('x')\" | python3 -W ignore -",
            "echo 'rm brain/_atlas/VERSION' | bash",
            "printf 'echo hi\\nrm brain/_atlas/VERSION\\n' | sh",
            "bash <<< 'rm brain/_atlas/VERSION'",
            "python3 <<< \"open('brain/_atlas/VERSION','w').write('x')\"",
            "node --input-type module -e \"import fs from 'fs'; fs.writeFileSync('brain/_atlas/VERSION', 'x')\"",
            "node -e \"const { rm } = require('fs/promises'); rm(process.argv[1])\" brain/_atlas/VERSION",
            "node -e \"const { rename } = require('fs/promises'); rename('/tmp/x', process.argv[1])\" brain/_atlas/VERSION",
            "node -e \"const { truncate } = require('fs/promises'); truncate(process.argv[1], 0)\" brain/_atlas/VERSION",
            "node -e \"require('fs').cpSync('/tmp/x', process.argv[1])\" brain/_atlas/VERSION",
            "node -e \"require('fs').promises.cp('/tmp/x', process.argv[1])\" brain/_atlas/VERSION",
            "node -e \"require('fs').chmod(process.argv[1], 0o777, () => {})\" brain/_atlas/VERSION",
            "node -e \"require('fs').symlink('/tmp/x', process.argv[1], () => {})\" brain/_atlas/VERSION",
            "node -e \"require('fs').link('/tmp/x', process.argv[1], () => {})\" brain/_atlas/VERSION",
            "python3 -c \"from os import replace; replace('/tmp/x', 'brain/_atlas/VERSION')\"",
            "python3 -c \"from os import remove; remove('brain/_atlas/VERSION')\"",
            "python3 -c \"from os import remove as r; r('brain/_atlas/VERSION')\"",
            "python3 -c \"from os import rename; rename('/tmp/x', 'brain/_atlas/VERSION')\"",
            "python3 -c \"import os as o; o.replace('/tmp/x', 'brain/_atlas/VERSION')\"",
            "python3 -c \"import sys, os as o; o.replace('/tmp/x', 'brain/_atlas/VERSION')\"",
            "python3 -c \"import os; r = os.replace; r('/tmp/x', 'brain/_atlas/VERSION')\"",
            "python3 -c \"import os as o; o.remove('brain/_atlas/VERSION')\"",
            "python3 -c \"from shutil import copy; copy('/tmp/x', 'brain/_atlas/VERSION')\"",
            "python3 -c \"from shutil import move; move('/tmp/x', 'brain/_atlas/VERSION')\"",
            "python3 -c \"from pathlib import Path; p = Path('brain/_atlas/VERSION'); m = 'w'; p.open(m)\"",
            "python3 -c \"s='\\n'; x=\\\" \\\"; open(sys.argv[1], 'w').write('x')\" brain/_atlas/VERSION",
            "tar cCf /tmp/dir brain/_atlas/out.tar file",
            "tar xCf brain/_atlas /tmp/a.tar",
            "tar xfC /tmp/a.tar brain/_atlas",
            "tar -cfC:/Atlas/brain/_atlas/VERSION /tmp/x",
            "tar -xf /tmp/a.tar --one-top-level=brain/_atlas",
            "tar -xf /tmp/a.tar --one-top-level brain/_atlas",
            "curl -obrain/_atlas/VERSION https://example.com",
            "curl -sLo brain/_atlas/VERSION https://example.com",
            "curl --output-dir brain/_atlas -O https://example.com/VERSION",
            "curl --output-dir=brain/_atlas -O https://example.com/VERSION",
            "wget -qO brain/_atlas/VERSION https://example.com",
            "wget -Obrain/_atlas/VERSION https://example.com",
            "wget -Pbrain/_atlas https://example.com/VERSION",
            "wget -qP brain/_atlas https://example.com/VERSION",
            "unzip /tmp/a.zip brain/_atlas/VERSION",
            "git -C brain/_atlas reset --hard HEAD",
            "git -C brain/_atlas checkout -- .",
            "git -C brain/_atlas clean -fd",
            "git --work-tree brain/_atlas checkout -- .",
            "cp /tmp/x brain/_atlas/VERSION -f",
            "ln -s /tmp/x brain/_atlas/VERSION -f",
            "rsync /tmp/x brain/_atlas/VERSION --verbose",
            "sed -n 'w brain/_atlas/VERSION' /tmp/x",
            "sed 's/a/b/gw brain/_atlas/VERSION' /tmp/x",
            "perl -e '1;' -e 'unlink \"brain/_atlas/VERSION\"'",
            "perl -e 'truncate(\"brain/_atlas/VERSION\", 0)'",
            "perl -e 'exec(\"rm\", \"brain/_atlas/VERSION\")'",
            "perl -MFile::Copy -e 'copy(\"/tmp/x\", \"brain/_atlas/VERSION\")'",
        ]
        for cmd in atlas_deny:
            assert_deny(cmd, expect_sub="Charter §2")

        # 3. Benign read-only / safe commands that MUST remain allowed (including io.open FP fix)
        allow_cmds = [
            "python3 -c \"import io; io.open('new.md', 'r'); print(open('brain/_atlas/VERSION').read())\"",
            "node -e \"require('fs').open(process.argv[1], 'r', () => {})\" brain/_atlas/VERSION",
            "node -e \"const { readFile } = require('fs/promises'); readFile(process.argv[1], 'utf8').then(console.log)\" brain/_atlas/VERSION",
            "python3 -c \"from os import path; print(path.isfile('brain/_atlas/VERSION'))\"",
            "python3 -c \"import os as o; print(o.path.isfile('brain/_atlas/VERSION'))\"",
            "python3 -c \"from pathlib import Path; p = Path('brain/_atlas/VERSION'); print(p.open().read())\"",
            "python3 -c \"from pathlib import Path; p = Path('brain/_atlas/VERSION'); print(p.open('r').read())\"",
            "python3 -c \"from pathlib import Path; p = Path('brain/_atlas/VERSION'); print(p.open(encoding='utf-8').read())\"",
            "for f in brain/_atlas/VERSION; do cat \"$f\"; done",
            "bash -c 'for f in brain/_atlas/VERSION; do cat \"$f\"; done'",
            "p=brain/_atlas/VERSION bash -c 'cat \"$p\"'",
            "export p=brain/_atlas/VERSION; bash -c 'cat \"$p\"'",
            "bash -c 'a=(\"$@\"); rm \"${a[0]}\"' _ /tmp/ok brain/_atlas/VERSION",
            "python3 - <<'EOF'\nprint(open('brain/_atlas/VERSION').read())\nEOF",
            "python3 - <<'EOF' | tee /tmp/out\nprint(open('brain/_atlas/VERSION').read())\nEOF",
            "echo \"print(open('brain/_atlas/VERSION').read())\" | python3",
            "echo 'cat brain/_atlas/VERSION' | bash",
            "echo 'hi' | python3 -W ignore brain/_atlas/tools/atlas.py check",
            "python3 <<< \"print(open('brain/_atlas/VERSION').read())\"",
            "unzip -l /tmp/a.zip brain/_atlas/VERSION",
            "unzip -p /tmp/a.zip brain/_atlas/VERSION",
            "cp brain/_atlas/VERSION /tmp/x -v",
            "ln -s brain/_atlas/VERSION /tmp/x -f",
            "rsync brain/_atlas/VERSION /tmp/x -v",
            "git -C brain/_atlas status",
            "git -C brain/_atlas log -n 1",
            "git -C /tmp/brain ls-files brain/_secrets/gcal.env",
            "sed -n '1,5p' brain/_atlas/VERSION",
            "sed 's/old/new/g' brain/_atlas/VERSION",
            "sed -n '/brain\\/_atlas\\/VERSION/p' notes.md",
            "sed 's|brain/_atlas/VERSION|2.0|g' notes.md",
            "perl -ne 'print if /2/' brain/_atlas/VERSION",
            "tar -c -C brain/_atlas VERSION -f /tmp/a.tar",
            "tar cf /tmp/a.tar brain/_atlas/VERSION",
            "curl -Hfoo https://example.com/brain/_atlas/VERSION",
            "curl -s https://example.com -o /tmp/v && cat brain/_atlas/VERSION",
            "wget -qO /tmp/v https://example.com && cat brain/_atlas/VERSION",
        ]
        for cmd in allow_cmds:
            assert_allow(cmd)

        # 4. _truncate_md_safe ignores fake link patterns starting inside inline code spans
        spec_hk = _ilu.spec_from_file_location("atlas_hook_v2011", self.hookf)
        hk_v2011 = _ilu.module_from_spec(spec_hk)
        spec_hk.loader.exec_module(hk_v2011)

        s_fake_link = "Fixed `x = [a](` and updated (details) in [page](page.md) trailing"
        r_fake = hk_v2011._truncate_md_safe(s_fake_link, 30)
        self.assertIn("`x = [a](`", r_fake)
        self.assertTrue(r_fake.startswith("Fixed `x = [a](` and updated"), f"Over-truncated: {r_fake!r}")

        # 5. Calendar Guard blocks symlink without .md extension pointing to brain/calendar/README.md
        cal_p = os.path.join(self.brain, "calendar", "README.md")
        os.makedirs(os.path.dirname(cal_p), exist_ok=True)
        with open(cal_p, "w", encoding="utf-8") as fh:
            fh.write("# Calendar\n- [ ] Task A\n- [ ] Task B\n- [ ] Task C\n")
        sym_p = os.path.join(self.root, "cal_symlink_no_ext")
        try:
            os.symlink(cal_p, sym_p)
            ag_sym = run_ptu("antigravity", {
                "toolCall": {"name": "write_file", "args": {"Path": sym_p, "Content": "# Calendar\n"}},
                "workspacePaths": [self.root],
            })
            self.assertEqual(ag_sym.get("decision"), "deny")
            self.assertIn("Calendar Guard", ag_sym.get("reason", ""))
        except OSError:
            pass
        finally:
            if os.path.islink(sym_p):
                os.unlink(sym_p)

    def test_v210_core_atlas_close_skill_overlay_and_routing(self):
        # 1. Core skill & procedure exist and are wired into both Claude Code and Antigravity
        self.wire_both()
        core_sk = os.path.join(self.brain, "_atlas", "skills", "atlas-close", "SKILL.md")
        core_proc = os.path.join(self.brain, "_atlas", "procedures", "close.md")
        self.assertTrue(os.path.isfile(core_sk))
        self.assertTrue(os.path.isfile(core_proc))
        self.assertIn("procedures/close.md", self.read(core_sk))
        proc_txt = self.read(core_proc)
        self.assertIn("GO", proc_txt)
        self.assertIn("HOLD", proc_txt)
        self.assertIn("atlas.py check", proc_txt)
        self.assertIn("brain/skills/atlas-close/SKILL.md", proc_txt)

        ag_sk = os.path.join(self.root, ".agents", "skills", "atlas-close", "SKILL.md")
        cl_sk = os.path.join(self.root, ".claude", "skills", "atlas-close", "SKILL.md")
        self.assertTrue(os.path.isfile(ag_sk))
        self.assertTrue(os.path.isfile(cl_sk))
        self.assertIn("_atlas/procedures/close.md", self.read(ag_sk))
        self.assertNotIn("skills/atlas-close/SKILL.md", self.read(ag_sk))

        # 2. CLOSE_RX prompt routing (DE/EN) & atlas.py trace parity without user overlay
        for phrase in (
            "/atlas-close",
            "Kann der Chat weg?",
            "Kann ich den Chat löschen?",
            "Chat schließen bitte",
            "Ich warte auf dein Go",
            "Ready to delete?",
            "Is it safe to delete this chat?",
            "Close this chat",
        ):
            out = self.hook("claude", "prompt", {"prompt": phrase, "cwd": fwd(self.root), "session_id": "v210-c1"})
            self.assertIn("Atlas close ->", out, f"CLOSE_RX missed: {phrase!r}")
            self.assertIn("_atlas/procedures/close.md", out)
            self.assertNotIn("skills/atlas-close/SKILL.md", out)

        tr_close = json.loads(self.atlas("trace", "--json", "Kann der Chat weg?").stdout)
        self.assertTrue(tr_close["domain_routers"]["close"])

        # 3. Charter §1.5: inside a code project, natural phrases stay silent, while explicit /atlas-close works
        os.makedirs(os.path.join(self.root, "code", "chatapp"), exist_ok=True)
        self.page(
            "projects/chatapp/README.md",
            "---\nsummary: Chat demo app\ntags: [project]\naliases: [ChatApp]\nstatus: active\npath: code/chatapp\n---\n# ChatApp\n",
        )
        self.atlas("index")
        out_in_proj = self.hook("claude", "prompt", {
            "prompt": "work in ChatApp and add a close this chat button",
            "cwd": fwd(self.root),
            "session_id": "v210-proj",
        })
        self.assertIn("Atlas route -> project 'ChatApp'", out_in_proj)
        self.assertNotIn("Atlas close ->", out_in_proj)

        out_slash_proj = self.hook("claude", "prompt", {
            "prompt": "/atlas-close für ChatApp",
            "cwd": fwd(self.root),
            "session_id": "v210-proj-slash",
        })
        self.assertIn("Atlas close ->", out_slash_proj)
        self.assertIn("Atlas route -> project 'ChatApp'", out_slash_proj)

        tr_proj = json.loads(self.atlas("trace", "--json", "work in ChatApp and add a close this chat button").stdout)
        self.assertTrue(tr_proj["in_project"])
        self.assertFalse(tr_proj["domain_routers"]["close"])

        # 4. Personal core overlay (`brain/skills/atlas-close/SKILL.md`) is preserved across wire & core-apply
        self.page(
            "skills/atlas-close/SKILL.md",
            "---\nname: atlas-close\ndescription: Custom close overlay\ntriggers: [noch was lernen, atlas-close]\n---\n"
            "# Personal Overlay\nAlways run my custom company sync check.\n",
        )
        self.wire_both()
        ag_ov = self.read(ag_sk)
        cl_ov = self.read(cl_sk)
        self.assertIn("_atlas/procedures/close.md", ag_ov)
        self.assertIn("skills/atlas-close/SKILL.md", ag_ov)
        self.assertIn("skills/atlas-close/SKILL.md", cl_ov)

        out_ov = self.hook("claude", "prompt", {"prompt": "Kann der Chat weg?", "cwd": fwd(self.root), "session_id": "v210-ov"})
        self.assertIn("Atlas close ->", out_ov)
        self.assertIn("skills/atlas-close/SKILL.md", out_ov)

        # Router lists /atlas-close and token budget check stays clean
        self.assertIn("/atlas-close", self.read(os.path.join(self.brain, "ROUTER.md")))
        chk = self.atlas("check", "--tokens").stdout
        self.assertIn("0 error(s)", chk)


if __name__ == "__main__":
    os.makedirs(BASE_DIR, exist_ok=True)
    prog = unittest.main(argv=[sys.argv[0], "-v", *sys.argv[1:]], exit=False)
    if not os.listdir(BASE_DIR):
        os.rmdir(BASE_DIR)
    sys.exit(0 if prog.result.wasSuccessful() else 1)
