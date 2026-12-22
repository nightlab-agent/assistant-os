"""End-to-end tests. Each test class works in a fresh temporary COPY of this repository, installs
the system there and calls the hooks the way Claude Code does (subprocess, JSON on stdin,
CLAUDE_PROJECT_DIR set). Nothing in the real folder is touched, no network is used.

  python .claude/tests/test_system.py            # all
  python .claude/tests/test_system.py -k guard   # by name
"""
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
PY = sys.executable
SID = "abcdef12-1111-2222-3333-444455556666"
INSTALLED_HERE = os.path.exists(os.path.join(REPO, ".claude", "installed.json"))   # running inside a user's folder
USER_TOP = {".git", "memory", "log", "inbox", "notes", "private", "CLAUDE.md"}
USER_CLAUDE = {".state", "settings.local.json", "installed.json", "hooks.json", "hooks.local.json", "machines",
               "tools.json", "projects.json", "guards.json", "workers.json", "skills"}


def pristine_copy(src, dst):
    """Copy only what a fresh clone has: system files, never the user's data or settings."""
    def ignore(d, names):
        rel = os.path.relpath(d, src).replace("\\", "/")
        skip = {"__pycache__"}
        if rel == ".":
            skip |= USER_TOP
        elif rel == ".claude":
            skip |= USER_CLAUDE
        return [n for n in names if n in skip]
    shutil.copytree(src, dst, ignore=ignore)
    shutil.copy2(os.path.join(dst, ".claude", "templates", "CLAUDE.bootstrap.md"), os.path.join(dst, "CLAUDE.md"))
    shutil.copytree(os.path.join(dst, ".claude", "modules", "core", "skills", "setup"),
                    os.path.join(dst, ".claude", "skills", "setup"))


class Base(unittest.TestCase):
    modules = "project-cards,scorecard,decisions,inbox,weekly-review"

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="assistant-test-")
        cls.root = os.path.join(cls.tmp, "brain")
        pristine_copy(REPO, cls.root)
        subprocess.run(["git", "init", "-q", cls.root], capture_output=True)
        for k, v in (("user.email", "test@example.invalid"), ("user.name", "test")):
            subprocess.run(["git", "config", k, v], cwd=cls.root, capture_output=True)
        r = cls.run_script("setup.py", ["init", "--assistant", "Ada", "--user", "Sam", "--modules", cls.modules])
        assert r.returncode == 0, r.stdout + r.stderr

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def env(cls):
        e = dict(os.environ, CLAUDE_PROJECT_DIR=cls.root, ASSISTANT_NO_JOBS="1", PYTHONIOENCODING="utf-8",
                 PYTHONUTF8="1")
        for k in ("ASSISTANT_ROOT", "ASSISTANT_INVOKED_BY", "ASSISTANT_PROBE", "CLAUDE_CODE_SESSION_ID"):
            e.pop(k, None)
        return e

    @classmethod
    def run_script(cls, script, args=(), payload=None, env=None, timeout=120):
        return subprocess.run([PY, os.path.join(cls.root, ".claude", "scripts", script)] + list(args),
                              cwd=cls.root, env=env or cls.env(), capture_output=True, timeout=timeout,
                              input=(json.dumps(payload) if payload is not None else "").encode("utf-8"))

    def hook(self, script, args=(), payload=None):
        """-> (hookSpecificOutput dict, CompletedProcess)"""
        r = self.run_script(script, args, payload if payload is not None else {"session_id": SID})
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        out = r.stdout.decode("utf-8").strip()
        return (json.loads(out)["hookSpecificOutput"] if out else {}), r

    def path(self, *p):
        return os.path.join(self.root, *p)

    def read(self, *p):
        with open(self.path(*p), encoding="utf-8") as f:
            return f.read()

    def write(self, rel, text):
        os.makedirs(os.path.dirname(self.path(rel)), exist_ok=True)
        with open(self.path(rel), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)

    def jsonl(self, *p):
        if not os.path.exists(self.path(*p)):
            return []
        return [json.loads(l) for l in self.read(*p).splitlines() if l.strip()]

    def month(self):
        return time.strftime("%Y-%m")

    def machine(self):
        return os.path.splitext(os.listdir(self.path(".claude", "machines"))[0])[0]


class TestSetup(Base):
    def test_skeleton_and_claude_md(self):
        for f in ("Core.md", "Last-Session.md", "Threads.md", "Rules.md", "Journal.md", "Decisions.md"):
            self.assertTrue(os.path.exists(self.path("memory", f)), f)
        md = self.read("CLAUDE.md")
        self.assertIn("Ada", md)
        self.assertIn("Sam", md)
        self.assertNotIn("{{", md)
        self.assertNotIn("assistant-os:bootstrap", md)
        self.assertIn("Project cards", md)

    def test_settings_are_project_scoped(self):
        s = json.loads(self.read(".claude", "settings.local.json"))
        cmds = [h["command"] for v in s["hooks"].values() for g in v for h in g["hooks"]]
        self.assertEqual(len(cmds), 12)
        self.assertTrue(all("$CLAUDE_PROJECT_DIR" in c for c in cmds))
        self.assertEqual(s["env"]["PYTHONUTF8"], "1")

    def test_skills_follow_modules(self):
        skills = set(os.listdir(self.path(".claude", "skills")))
        self.assertTrue({"setup", "update", "session-close", "doctor", "inbox-process", "weekly-review"} <= skills)
        self.assertNotIn("orchestrate", skills)
        r = self.run_script("setup.py", ["enable", "workers"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("orchestrate", os.listdir(self.path(".claude", "skills")))
        hooks = json.loads(self.read(".claude", "hooks.json"))["hooks"]
        self.assertTrue(any(h["script"] == "worker_task.py" for h in hooks))
        self.run_script("setup.py", ["disable", "workers"])
        self.assertNotIn("orchestrate", os.listdir(self.path(".claude", "skills")))
        self.assertFalse(any(h["script"] == "worker_task.py"
                             for h in json.loads(self.read(".claude", "hooks.json"))["hooks"]))

    def test_init_never_overwrites_memory(self):
        self.write("memory/Core.md", "MINE\n")
        self.run_script("setup.py", ["init", "--assistant", "Ada", "--user", "Sam"])
        self.assertEqual(self.read("memory", "Core.md"), "MINE\n")

    def test_user_edits_to_claude_md_survive_apply(self):
        self.write("CLAUDE.md", self.read("CLAUDE.md") + "\n## My own section\nkeep me\n")
        self.run_script("setup.py", ["apply"])
        self.assertIn("keep me", self.read("CLAUDE.md"))

    def test_doctor_is_green(self):
        r = self.run_script("doctor.py")
        out = r.stdout.decode("utf-8")
        self.assertEqual(r.returncode, 0, out)
        self.assertIn(" 0 FAIL", out)


class TestSessionHooks(Base):
    def test_start_injects_bridge_threads_rules(self):
        out, _ = self.hook("hook.py", ["start"])
        ctx = out["additionalContext"]
        self.assertIn("[Memory - Last Session]", ctx)
        self.assertIn("[Machine]", ctx)
        self.assertIn("Identity: Ada", ctx)
        self.assertLess(len(ctx), 10000)
        t, _ = self.hook("session_context.py", ["threads"])
        self.assertIn("> **Summary (", t["additionalContext"])
        r, _ = self.hook("session_context.py", ["rules"])
        self.assertIn("[Memory - Rules]", r["additionalContext"])

    def test_big_bridge_is_trimmed_not_dumped(self):
        old = self.read("memory", "Last-Session.md")
        self.write("memory/Last-Session.md", old + "\n## [Z] old\n" + ("- filler line\n" * 2000))
        out, _ = self.hook("hook.py", ["start"])
        self.assertLess(len(out["additionalContext"]), 10000)
        self.assertIn("continues in memory/Last-Session.md", out["additionalContext"])
        self.write("memory/Last-Session.md", old)

    def test_interim_note_reminder_and_silence_after_record(self):
        p = {"session_id": "11111111-aaaa"}
        time.sleep(1.1)   # a record another test wrote in this second would count as ours
        self.hook("hook.py", ["start"], p)
        outs = [self.hook("hook.py", ["prompt"], p)[0] for _ in range(6)]
        self.assertTrue(all(not o for o in outs[:5]))
        self.assertIn("[Interim note]", outs[5]["additionalContext"])
        r = self.run_script("work_log.py", ["add", "--summary", "did a thing", "--ref", "memory/Core.md"])
        self.assertEqual(r.returncode, 0, r.stdout)
        outs = [self.hook("hook.py", ["prompt"], p)[0] for _ in range(6)]
        self.assertTrue(all(not o for o in outs), outs)

    def test_long_session_without_records_leaves_an_empty_auto_note(self):
        p = {"session_id": "22222222-bbbb", "transcript_path": ""}
        time.sleep(1.1)   # records of earlier tests carry no session id: keep them out of this second
        self.hook("hook.py", ["start"], p)
        for _ in range(9):
            self.hook("hook.py", ["prompt"], p)
        self.hook("hook.py", ["end"], p)
        rows = self.jsonl("log", "sessions", self.month(), self.machine() + ".jsonl")
        mine = [r for r in rows if r["session"].startswith("22222222")]
        self.assertEqual(mine[-1]["memory"], "auto-empty")
        self.assertEqual(mine[-1]["prompts"], 9)
        text = self.read("memory", "Last-Session.md")
        self.assertIn("[auto·22222222]", text)
        self.assertIn("No work record", text)
        out, _ = self.hook("hook.py", ["start"], {"session_id": "33333333-cccc"})
        self.assertIn("ended without being closed", out["additionalContext"])   # the bridge itself says so

    def test_session_that_left_nothing_is_flagged_once(self):
        p = {"session_id": "not-a-hex-id", "transcript_path": ""}   # no automatic note possible
        self.hook("hook.py", ["start"], p)
        for _ in range(9):
            self.hook("hook.py", ["prompt"], p)
        self.hook("hook.py", ["end"], p)
        rows = self.jsonl("log", "sessions", self.month(), self.machine() + ".jsonl")
        self.assertEqual([r for r in rows if r["session"] == "not-a-hex-id"][-1]["memory"], "none")
        out, _ = self.hook("hook.py", ["start"], {"session_id": "34343434"})
        self.assertIn("ended without a memory update", out["additionalContext"])
        out, _ = self.hook("hook.py", ["start"], {"session_id": "34343434"})
        self.assertNotIn("ended without a memory update", out["additionalContext"])   # shown once

    def test_auto_note_built_from_work_records(self):
        sid = "0a1b2c3d-dddd"
        p = {"session_id": sid, "transcript_path": ""}
        self.hook("hook.py", ["start"], p)
        env = dict(self.env(), CLAUDE_CODE_SESSION_ID=sid)   # same second as the start: must still count
        self.run_script("work_log.py", ["add", "--summary", "Wired the auto note", "--ref", "memory/Core.md",
                                        "--project", "demo"], env=env)
        self.hook("hook.py", ["prompt"], p)
        self.hook("hook.py", ["end"], p)
        text = self.read("memory", "Last-Session.md")
        self.assertIn("## [auto·0a1b2c3d]", text)
        self.assertIn("Wired the auto note", text)
        self.assertLess(text.index("[auto·0a1b2c3d]"), text.index("## [A]"))
        rows = self.jsonl("log", "sessions", self.month(), self.machine() + ".jsonl")
        self.assertEqual([r for r in rows if r["session"].startswith("0a1b2c3d")][-1]["memory"], "auto")
        r = self.run_script("auto_note.py", ["clear", "--session", sid])
        self.assertNotIn("[auto·0a1b2c3d]", self.read("memory", "Last-Session.md"))

    def test_hook_never_crashes_on_garbage_input(self):
        r = subprocess.run([PY, self.path(".claude", "scripts", "hook.py"), "start"], cwd=self.root,
                           env=self.env(), input=b"\xef\xbb\xbf{not json", capture_output=True)
        self.assertEqual(r.returncode, 0)
        r = subprocess.run([PY, self.path(".claude", "scripts", "guard.py"), "pre"], cwd=self.root,
                           env=self.env(), input=b'{"tool_input": {"command": "C:\\Users\\x"}}', capture_output=True)
        self.assertEqual(r.returncode, 0)


class TestRecallAndLessons(Base):
    def test_recall_injects_once_per_session_and_logs(self):
        p = {"session_id": "44444444-eeee",
             "prompt": "write the config file with python inside a bash heredoc and escape the backslash"}
        out, _ = self.hook("recall.py", [], p)
        self.assertIn("heredoc-escape-corruption", out["additionalContext"])
        out2, _ = self.hook("recall.py", [], p)
        self.assertEqual(out2, {})
        rows = self.jsonl("log", "recall", self.month(), self.machine() + ".jsonl")
        self.assertIn("heredoc-escape-corruption", rows[-1]["lessons"])

    def test_synthetic_top_three_recall(self):
        with open(os.path.join(HERE, "fixtures", "recall_cases.json"), encoding="utf-8") as f:
            cases = json.load(f)

        # These invented lessons belong only to the harness's temporary installed copy.
        invented_lessons = {
            "charger-cable-variable": (
                "---\nname: charger-cable-variable\n"
                "description: Compare charger output with the USB-C cable and wattmeter recorded because cable resistance changes readings\n---\n"
                "A charger comparison is meaningful only when the USB-C cable and wattmeter are recorded together; a high-resistance cable can make a good charger look weak.\n"),
            "serial-log-before-settings": (
                "---\nname: serial-log-before-settings\n"
                "description: Capture timestamped serial logs before changing firmware settings to separate reboot failures from command responses\n---\n"
                "Capture the serial console with timestamps before changing firmware settings; this separates reboot errors from command responses and makes the sequence reproducible.\n"),
            "backup-before-schema-migration": (
                "---\nname: backup-before-schema-migration\n"
                "description: Export and verify a separate database backup before schema migration because an in-place migration is not a backup\n---\n"
                "Export the current database to a separate file and verify its checksum before running a schema migration; an in-place migration is not a backup.\n"),
        }
        for lesson_name, lesson_text in invented_lessons.items():
            self.write("memory/lessons/" + lesson_name + ".md", lesson_text)

        def hits_for(items, start):
            hits = 0
            for offset, case in enumerate(items):
                out, _ = self.hook("recall.py", [], {
                    "session_id": "recall-benchmark-%02d" % (start + offset), "prompt": case["query"]})
                hits += case["expected"] in out.get("additionalContext", "")
            return hits

        hits = hits_for(cases, 0)
        print("synthetic top-three recall: %d/%d" % (hits, len(cases)))
        # The clean baseline is 19/20 through the hook; require that full 95% result.
        self.assertGreaterEqual(hits, 19, "synthetic expected lessons should appear in at least 19/20 prompts")

        expected_lesson = "heredoc-escape-corruption"
        lesson_path = self.path("memory", "lessons", expected_lesson + ".md")
        with open(lesson_path, encoding="utf-8") as f:
            lesson = f.read()
        missing_cases = [case for case in cases if case["expected"] == expected_lesson]
        cache = self.path(".claude", ".state", "recall-index.json")
        try:
            os.remove(lesson_path)
            if os.path.exists(cache):
                os.remove(cache)
            mutation_hits = hits_for(missing_cases, 100)
        finally:
            self.write("memory/lessons/" + expected_lesson + ".md", lesson)
            if os.path.exists(cache):
                os.remove(cache)
        print("missing-lesson mutation recall: %d/%d" % (mutation_hits, len(missing_cases)))
        self.assertEqual(mutation_hits, 0, "removing the expected lesson must remove its benchmark hits")
        self.assertGreater(hits, mutation_hits, "the benchmark must detect a missing expected lesson")

    def test_small_talk_injects_nothing(self):
        out, _ = self.hook("recall.py", [], {"session_id": "55555555", "prompt": "ok thanks, go on please"})
        self.assertEqual(out, {})

    def test_private_note_and_private_folder_are_never_recalled(self):
        self.write("notes/zebra-plan.md", "---\ntitle: Zebra plan\nvisibility: private\n---\nquokka wombat zebra migration plan\n")
        self.write("private/quokka.md", "---\ntitle: Quokka\n---\nquokka wombat zebra migration plan\n")
        self.write("notes/open-zebra.md", "---\ntitle: Open zebra\n---\nquokka wombat zebra migration plan, public part\n")
        out, _ = self.hook("recall.py", [], {"session_id": "66666666", "prompt": "what was the quokka wombat zebra migration plan"})
        ctx = out.get("additionalContext", "")
        self.assertIn("open-zebra", ctx)
        self.assertNotIn("zebra-plan", ctx)
        self.assertNotIn("private/", ctx)

    def test_lesson_with_secret_is_not_injected_with_body(self):
        self.write("memory/lessons/vendor-portal-login.md",
                   "---\nname: vendor-portal-login\ndescription: how to log in to the vendor portal dashboard\n---\n"
                   "Vendor portal dashboard login. password: hunter2hunter2hunter2\n")
        out, _ = self.hook("recall.py", [], {"session_id": "77777777", "prompt": "log in to the vendor portal dashboard"})
        ctx = out.get("additionalContext", "")
        self.assertIn("vendor-portal-login", ctx)
        self.assertNotIn("hunter2", ctx)

    def test_verdicts_and_report(self):
        r = self.run_script("lesson_tracker.py", ["add", "--lesson", "heredoc-escape-corruption", "--verdict",
                                                  "recurred", "--note", "did it again", "--session", "s1"])
        self.assertEqual(r.returncode, 0, r.stdout)
        out = self.run_script("lesson_tracker.py", ["report"]).stdout.decode("utf-8")
        self.assertIn("heredoc-escape-corruption (x", out)
        self.assertIn("named in a guard/skill", out)
        r = self.run_script("lesson_tracker.py", ["add", "--lesson", "no-such", "--verdict", "helped"])
        self.assertEqual(r.returncode, 1)

    def test_auto_verdict_needs_evidence(self):
        sid = "88888888-ffff"
        self.hook("recall.py", [], {"session_id": sid, "prompt": "scan staged changes for keys tokens passwords before commit secret"})
        tr = self.path("transcript.jsonl")
        with open(tr, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Applying secret-scan-before-commit: scanning staged files."}]}}) + "\n")
        self.run_script("lesson_tracker.py", ["auto", "--transcript", tr, "--session", sid])
        fb = self.jsonl("log", "lesson-feedback", self.month(), self.machine() + ".jsonl")
        auto = [r for r in fb if r.get("auto")]
        self.assertEqual([r["lesson"] for r in auto], ["secret-scan-before-commit"])
        self.assertTrue(all(r["verdict"] == "helped" for r in auto))   # never an automatic "irrelevant"


class TestGuards(Base):
    def decide(self, command, tool="Bash", event="pre", sid="99999999"):
        out, _ = self.hook("guard.py", [event], {"session_id": sid, "tool_name": tool, "cwd": self.root,
                                                 "tool_input": {"command": command}})
        return out

    def test_harmless_command_passes(self):
        self.assertEqual(self.decide("ls -la && git status"), {})
        self.assertEqual(self.decide("git push origin main"), {})
        self.assertEqual(self.decide("git push --force-with-lease origin main"), {})
        self.assertEqual(self.decide("rm -rf node_modules"), {})

    def test_destructive_commands_ask(self):
        for cmd in ("git push --force origin main", "git push -f", "git reset --hard HEAD~1",
                    "git checkout -- notes/a.md", "rm -rf notes", "Remove-Item notes -Recurse -Force"):
            self.assertEqual(self.decide(cmd).get("permissionDecision"), "ask", cmd)

    def test_recursive_delete_reads_flags_and_targets(self):
        for cmd in ("rm -r notes", "rm -r -f notes", "rm --recursive --force notes", "rm -f -vR notes", "rm notes -r",
                    "find notes -delete", "find . -name '*.md' -delete", "find . ! -name dist -delete",
                    "find notes -exec rm -rf {} +", "rm -rf notes && npm run build", "npm run build; rm -rf notes",
                    "rm -rf dist notes", "rm -rf dist \\\n  notes", "rm -rf dist 2>&1 notes", "ls dist | xargs rm -rf",
                    "bash -c 'rm -rf notes'", "git rm -rf notes", "Remove-Item -Recurse:$true dist, notes",
                    "rmdir /s /q notes", "rmdir /q /s notes", "echo 'a # b'; rm -rf notes", "rm -rf dist\nrm -rf notes",
                    "if (Test-Path .git) { Remove-Item .git -Recurse -Force }", "find . -name .git -exec rm -r {} +",
                    'Remove-Item "notes #1" -Recurse', 'Remove-Item "Q&A" -Recurse', "ls -->\nrm -rf notes",
                    'powershell -Command "Remove-Item notes -Recurse"', "# the old `notes`\nrm -rf notes",
                    "# in C:\\work\\\nrm -rf notes", "bash <<< 'rm -rf notes'", "Remove-Item dist,\nnotes -Recurse",
                    'Remove-Item "C:\\notes\\" -Recurse; Write-Host "done"'):
            self.assertEqual(self.decide(cmd).get("permissionDecision"), "ask", cmd)
        for cmd in ("rm -rf dist build", "rm -rf ./dist 2>/dev/null || true", "rm -r dist # old notes", "(rm -rf dist)", "rm -rf dist; ls notes", "bash -c 'rm -rf dist && ls notes'", "git -C x rm -r notes",
                    "if (Test-Path dist) { Remove-Item dist -Recurse }", "find dist -name '*.map' -delete", "rm -rf dist \\\n  build && ls notes",
                    'rm -rf "/tmp/my notes"', "find . -name __pycache__ -exec rm -rf {} +", "find dist -delete",
                    "find notes -name '*.md'", "rm notes/a.md", "rm -f notes/a.md", "tool run --rm -r notes",
                    "git rm -r --cached notes", "rmdir /s /q dist", "Remove-Item -Force notes/a.md",
                    "Remove-Item -Recurse -Force dist -ErrorAction SilentlyContinue"):
            self.assertEqual(self.decide(cmd), {}, cmd)

    def test_heredoc_python_write_is_denied_and_counted(self):
        cmd = "python - <<'EOF'\nopen('x.cs','w').write('a\\nb')\nEOF"
        out = self.decide(cmd)
        self.assertEqual(out.get("permissionDecision"), "deny")
        self.assertIn("heredoc", out["permissionDecisionReason"])
        fb = self.jsonl("log", "lesson-feedback", self.month(), self.machine() + ".jsonl")
        self.assertTrue(any(r["lesson"] == "heredoc-escape-corruption" and r["verdict"] == "recurred" for r in fb))
        # reading with a heredoc is fine
        self.assertEqual(self.decide("python - <<'EOF'\nprint(open('x').read().replace('\\n',' '))\nEOF"), {})

    def test_commit_with_staged_secret_is_denied(self):
        self.write("notes/cfg.md", "api_key = 'sk-" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4" + "'\n")
        subprocess.run(["git", "add", "notes/cfg.md"], cwd=self.root, capture_output=True)
        out = self.decide("git commit -m 'add config'")
        self.assertEqual(out.get("permissionDecision"), "deny")
        self.assertNotIn("a1B2c3D4", json.dumps(out))            # the value is never echoed
        subprocess.run(["git", "reset", "-q", "notes/cfg.md"], cwd=self.root, capture_output=True)
        os.remove(self.path("notes", "cfg.md"))
        self.assertEqual(self.decide("git commit -m 'clean'"), {})

    def test_commit_that_stages_by_itself_is_scanned(self):
        def git(*args):
            r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"] + list(args),
                               cwd=repo, capture_output=True)
            self.assertEqual(r.returncode, 0, r.stderr)

        def decision(command, sub=""):
            out, _ = self.hook("guard.py", ["pre"], {"session_id": "c0c0c0c0", "tool_name": "Bash",
                                                     "cwd": os.path.join(repo, sub), "tool_input": {"command": command}})
            self.assertNotIn("a1B2c3D4", json.dumps(out))        # the value is never echoed
            return out.get("permissionDecision")

        def put(name, body):
            with open(os.path.join(repo, name), "wb") as f:
                f.write(body)

        fake = ("key = 'sk-" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4" + "'\n").encode()
        repo = tempfile.mkdtemp(prefix="guard-repo-")
        self.addCleanup(shutil.rmtree, repo, True)
        git("init", "-q")
        os.mkdir(os.path.join(repo, "sub"))

        put("leak.py", fake)                                      # untracked, and no commit yet
        for cmd in ("git add leak.py && git commit -m x", "git add -A; git commit -m x", "git add .\ngit commit -m x",
                    "# Don't add junk\ngit add -A\ngit commit -m 'x'",
                    "git commit -m one && git add -A && git commit -m two",
                    "cat > a.md <<EOF\nDon't\nEOF\ngit add -A && git commit -m x"):
            self.assertEqual(decision(cmd), "deny", cmd)
        self.assertEqual(decision("git add -A && git commit -m x", "sub"), "deny")
        for cmd in ("git commit -m x", "git commit -am x", "git commit -m x && git add leak.py",
                    "git commit -m 'git add leak.py; then -a'"):
            self.assertIsNone(decision(cmd), cmd)                 # leak.py is not part of these

        put("leak.py", b"key = None\n")
        git("add", "leak.py")
        git("commit", "-q", "-m", "clean")
        put("leak.py", fake)                                      # tracked and changed
        for cmd in ("git commit -am x", "git commit -qam x", "git commit -a -m x", "git commit --all -m x",
                    "git commit \\\n  -am x", "git add leak.py && git commit -m x"):
            self.assertEqual(decision(cmd), "deny", cmd)
        for cmd in ("git commit -m x", "git commit -m 'use -a'", "git commit -ma", "git commit --amend -m x", "git commit --dry-run -a",
                    "cat > a.md <<EOF\ngit commit -am x\nEOF"):
            self.assertIsNone(decision(cmd), cmd)

        other = os.path.join(repo, "other repo")                  # the folder that is committed counts
        subprocess.run(["git", "clone", "-q", repo, other], capture_output=True)
        for cmd in ('cd "other repo" && git commit -am x', 'git -C "other repo" commit -am x'):
            self.assertIsNone(decision(cmd), cmd)
        self.assertEqual(decision("cd .. && git commit -am x", "sub"), "deny")
        git("config", "diff.relative", "true")
        self.assertEqual(decision("git commit -am x", "sub"), "deny")
        self.assertEqual(decision("git -C .. commit -am x", "other repo"), "deny")
        shutil.rmtree(other, True)

        put("leak.py", b"key = None\n")
        put("image.bin", b"\0" + fake)
        put("big.txt", b"x" * (1024 * 1024) + fake)
        put(".gitignore", b"local.env\n")
        put("local.env", fake)
        self.assertIsNone(decision("git add -A && git commit -m x"))    # binary, too large, ignored

    def test_commit_reminder_is_quiet_after_work_log(self):
        out = self.decide("git commit -m x", event="post", sid="a0a0a0a0")
        self.assertIn("[Assume interruption]", out["additionalContext"])
        self.assertEqual(self.decide("git commit -m y", event="post", sid="a0a0a0a0"), {})   # quiet window
        self.decide("python .claude/scripts/work_log.py add --summary s", event="post", sid="b0b0b0b0")
        self.assertEqual(self.decide("git commit -m z", event="post", sid="b0b0b0b0"), {})

    def test_user_guard_from_json(self):
        g = json.loads(self.read(".claude", "guards.json"))
        g["guards"].append({"id": "no-prod-db", "event": "pre", "tools": ["Bash"], "pattern": "psql .*prod",
                            "action": "deny", "message": "never touch prod from here"})
        self.write(".claude/guards.json", json.dumps(g))
        self.assertEqual(self.decide("psql -h prod-db -c 'drop table x'").get("permissionDecision"), "deny")

    def test_broken_guards_file_never_blocks(self):
        good = self.read(".claude", "guards.json")
        self.write(".claude/guards.json", "{ not json")
        self.assertEqual(self.decide("git push --force"), {})
        self.write(".claude/guards.json", good)


class TestWorkAndArchive(Base):
    def test_work_log_rejects_bad_refs(self):
        r = self.run_script("work_log.py", ["add", "--summary", "x", "--ref", "nope/missing.md"])
        self.assertEqual(r.returncode, 1)
        r = self.run_script("work_log.py", ["add", "--summary", "x", "--ref", "../outside.md"])
        self.assertEqual(r.returncode, 1)
        r = self.run_script("work_log.py", ["add", "--summary", "token: abcdefgh12345678", "--ref", "memory/Core.md"])
        self.assertEqual(r.returncode, 1)
        r = self.run_script("work_log.py", ["add", "--summary", "Shipped it", "--ref", "memory/Core.md"])
        self.assertEqual(r.returncode, 0)
        self.assertIn("Shipped it", self.run_script("work_log.py", ["recap", "--days", "1"]).stdout.decode("utf-8"))

    def test_work_log_recap_reports_invalid_arguments(self):
        for args, expected in [
            (["--since", "1 December"], "ISO"),
            (["--days", "x"], "integer"),
            (["--until", "yesterday"], "ISO"),
            (["--limit", "x"], "integer"),
            (["--since"], "expected"),
        ]:
            with self.subTest(args=args):
                r = self.run_script("work_log.py", ["recap"] + args)
                error = r.stderr.decode("utf-8")
                self.assertEqual(r.returncode, 1)
                self.assertIn(args[0], error)
                self.assertIn(expected, error)
                self.assertEqual(len(error.strip().splitlines()), 1, error)

    def test_work_log_recap_treats_naive_dates_as_local(self):
        self.write("log/work/2000-01/naive.md",
                   "---\ncreated: 2000-01-02T10:00:00\n---\n\nManual local record\n")
        self.write("log/work/1999-12/aware.md",
                   "---\ncreated: 1999-12-31T02:00:00+00:00\n---\n\nEarlier aware record\n")
        r = self.run_script("work_log.py", ["recap", "--since", "2000-01-02T09:59",
                                           "--until", "2000-01-02T10:01"])
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout.decode("utf-8")
        self.assertIn("Manual local record", out)
        self.assertNotIn("Earlier aware record", out)

    def test_archive_moves_old_sections_and_collects_decisions(self):
        head = self.read("memory", "Last-Session.md").split("## [A]")[0]
        secs = []
        for i, name in enumerate(["D", "C", "B"]):
            secs.append("## [%s] 2026-01-0%d · test\n\n- **Decision (db):** use engine %s\n%s\n" % (
                name, 9 - i, name, "- filler text for size\n" * 150))
        self.write("memory/Last-Session.md", head + "".join(secs))
        dry = self.run_script("session_close.py", ["archive"]).stdout.decode("utf-8")
        self.assertIn("dry run", dry)
        self.assertIn("## [B]", self.read("memory", "Last-Session.md"))
        self.run_script("session_close.py", ["archive", "--apply"])
        now = self.read("memory", "Last-Session.md")
        self.assertIn("## [D]", now)
        self.assertIn("## [C]", now)
        self.assertNotIn("## [B]", now)
        arch = [f for f in os.listdir(self.path("memory", "archive")) if f.startswith("Last-Session-")]
        self.assertEqual(len(arch), 1)
        a = self.read("memory", "archive", arch[0])
        self.assertIn("## [B]", a)
        self.assertIn("visibility: private", a)
        self.assertIn("use engine B", self.read("memory", "Decisions.md"))

    def test_decision_network_flags_stale_note(self):
        self.write("notes/pricing.md", "---\ntitle: pricing\nmodified: 2026-01-01\n---\nold price 10\n")
        self.write("notes/meeting.md", "---\ntitle: meeting\nmodified: %s\n---\n- **Decision (price):** 12 from now on "
                   "(%s) · affects: [[pricing]]\n- `**Decision:** example in code` · affects: [[ghost]]\n"
                   % (time.strftime("%Y-%m-%d"), time.strftime("%Y-%m-%d")))
        r = self.run_script("decision_impact.py", ["check", "--days", "3"])
        out = r.stdout.decode("utf-8")
        self.assertEqual(r.returncode, 1)
        self.assertIn("STALE", out)
        self.assertIn("pricing.md", out)
        self.assertNotIn("ghost", out)

    def test_project_card_once_per_session(self):
        self.write(".claude/projects.json", json.dumps({"projects": {"rocket": {
            "title": "Rocket", "paths": ["notes/rocket"], "aliases": ["rocket app"],
            "rules": ["Run the tests before every commit."], "lessons": ["secret-scan-before-commit"]}}}))
        self.write("notes/rocket/plan.md", "---\ntitle: plan\n---\nplan\n")
        p = {"session_id": "c0c0c0c0", "tool_name": "Read", "cwd": self.root,
             "tool_input": {"file_path": self.path("notes", "rocket", "plan.md")}}
        out, _ = self.hook("project_context.py", ["tool"], p)
        self.assertIn("[Project] Rocket", out["additionalContext"])
        self.assertIn("Run the tests", out["additionalContext"])
        self.assertIn("secret-scan-before-commit", out["additionalContext"])
        self.assertEqual(self.hook("project_context.py", ["tool"], p)[0], {})
        out, _ = self.hook("project_context.py", ["prompt"], {"session_id": "d0d0d0d0", "prompt": "is the Rocket App build green?"})
        self.assertIn("[Project] Rocket", out["additionalContext"])
        out, _ = self.hook("project_context.py", ["prompt"], {"session_id": "e0e0e0e0", "prompt": "what about rockets in general"})
        self.assertEqual(out, {})

    def test_scorecard_counts_recurrence(self):
        self.run_script("lesson_tracker.py", ["add", "--lesson", "heredoc-escape-corruption", "--verdict",
                                              "recurred", "--session", "s9"])
        c = json.loads(self.run_script("scorecard.py", ["--json"]).stdout.decode("utf-8"))
        m = {l["measure"]: l for l in c["lines"]}
        self.assertGreaterEqual(m["repeated_mistakes"]["value"], 1)
        self.assertIsNone(m["lesson_undecided"]["value"])     # too small a sample to judge


@unittest.skipIf(os.environ.get("ASSISTANT_UPDATE_RUNNING"), "already inside an update run")
class TestUpdate(Base):
    def make_source(self, version="9.9.9"):
        src = os.path.join(self.tmp, "upstream-%s" % version)
        pristine_copy(REPO, src)
        with open(os.path.join(src, ".claude", "VERSION"), "w") as f:
            f.write(version + "\n")
        with open(os.path.join(src, ".claude", "scripts", "new_feature.py"), "w") as f:
            f.write("print('new')\n")
        with open(os.path.join(src, ".claude", "scripts", "work_log.py"), "a") as f:
            f.write("\n# upstream change\n")
        gp = os.path.join(src, ".claude", "templates", "root", ".claude", "guards.json")
        with open(gp, encoding="utf-8") as f:
            g = json.load(f)
        g["guards"].append({"id": "brand-new-guard", "event": "pre", "pattern": "zzz", "action": "remind", "message": "m"})
        with open(gp, "w", encoding="utf-8") as f:
            json.dump(g, f)
        with open(os.path.join(src, "CHANGELOG.md"), "a", encoding="utf-8") as f:
            f.write("\n## v9.9.9\n- A shiny thing.\n")
        return src

    def test_apply_keeps_user_data_and_rollback_restores(self):
        self.write("memory/Core.md", "MY CORE\n")
        self.write("CLAUDE.md", self.read("CLAUDE.md") + "\nMY LINE\n")
        g = json.loads(self.read(".claude", "guards.json"))
        g["guards"][0]["message"] = "MY EDITED MESSAGE"
        self.write(".claude/guards.json", json.dumps(g))
        before = self.read(".claude", "scripts", "work_log.py")
        r = self.run_script("update.py", ["apply", "--from", self.make_source()], timeout=900)
        out = r.stdout.decode("utf-8")
        self.assertEqual(r.returncode, 0, out + r.stderr.decode("utf-8", "replace"))
        self.assertIn('"tests": "passed"', out)
        self.assertIn("A shiny thing", out)
        self.assertEqual(self.read(".claude", "VERSION").strip(), "9.9.9")
        self.assertEqual(json.loads(self.read(".claude", "installed.json"))["version"], "9.9.9")
        self.assertTrue(os.path.exists(self.path(".claude", "scripts", "new_feature.py")))
        self.assertIn("# upstream change", self.read(".claude", "scripts", "work_log.py"))
        self.assertEqual(self.read("memory", "Core.md"), "MY CORE\n")
        self.assertIn("MY LINE", self.read("CLAUDE.md"))
        ids = {x["id"]: x for x in json.loads(self.read(".claude", "guards.json"))["guards"]}
        self.assertIn("brand-new-guard", ids)
        self.assertEqual(ids[g["guards"][0]["id"]]["message"], "MY EDITED MESSAGE")
        r = self.run_script("update.py", ["rollback"])
        self.assertEqual(r.returncode, 0, r.stdout.decode("utf-8") + r.stderr.decode("utf-8", "replace"))
        self.assertEqual(self.read(".claude", "scripts", "work_log.py"), before)
        self.assertFalse(os.path.exists(self.path(".claude", "scripts", "new_feature.py")))
        with open(os.path.join(REPO, ".claude", "VERSION")) as f:
            self.assertEqual(self.read(".claude", "VERSION").strip(), f.read().strip())
        self.assertEqual(self.read("memory", "Core.md"), "MY CORE\n")

    def test_brief_uses_cache_only(self):
        self.write(".claude/.state/update-check.json", json.dumps({"ts": time.time(), "newer": True,
                                                                    "remote": "99.0.0", "local": "0.1.0"}))
        out = self.run_script("update.py", ["brief"]).stdout.decode("utf-8")
        self.assertIn("99.0.0", out)


class TestBrainWeb(Base):
    def get(self, port, host, path="/"):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            c.putrequest("GET", path, skip_host=True)
            if host is not None:
                c.putheader("Host", host)
            c.endheaders()
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()

    def test_answers_only_to_local_host_names(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.write("memory/Last-Session.md", "## Bridge\n- REBIND-CANARY\n")
        proc = subprocess.Popen([PY, self.path(".claude", "scripts", "brain_web.py"), "serve", "--port", str(port)],
                                cwd=self.root, env=self.env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                try:
                    self.get(port, "127.0.0.1", "/ping")
                    break
                except OSError:
                    time.sleep(0.1)
            for host in ("127.0.0.1:%d" % port, "localhost:%d" % port, "LOCALHOST"):
                status, body = self.get(port, host)
                self.assertEqual(status, 200, host)
                self.assertIn(b"REBIND-CANARY", body)
            for host in ("example.com", "127.0.0.1.example.com:%d" % port, "localhost.example.com", "", None):
                for path in ("/", "/ping"):
                    status, body = self.get(port, host, path)
                    self.assertEqual(status, 403, (host, path))
                    self.assertNotIn(b"REBIND-CANARY", body)
        finally:
            proc.terminate()
            proc.wait(10)


@unittest.skipIf(INSTALLED_HERE, "this is an installed folder, not the public repository")
class TestRepositoryHygiene(unittest.TestCase):
    """The public repository must not carry anything personal or machine-specific."""
    FORBIDDEN = ["batuhan", "batuos", "dayı", "850-", "kasa", "ozkan", "bileklik", "rönesans", "ronesans",
                 "evren", "avenoxbeyin", "c:\\\\users", "c:/users", "d:/40-", "onedrive"]
    ALLOW = {  # file -> words allowed there (attribution, upstream URL)
        "README.md": {"avenoxbeyin", "ozkan", "batuhan"}, "README.tr.md": {"avenoxbeyin", "ozkan", "batuhan", "kasa"},
        "LICENSE": {"avenoxbeyin", "ozkan", "batuhan"}, "upstream.json": {"ozkan", "batuhan"},
        "CHANGELOG.md": {"avenoxbeyin"}, "CONTRIBUTING.md": {"ozkan", "batuhan"},
        "test_system.py": set(FORBIDDEN),
    }

    def test_no_personal_leftovers(self):
        bad = []
        for base, dirs, files in os.walk(REPO):
            dirs[:] = [d for d in dirs if d not in (".git", ".state", "__pycache__", "memory", "log", "private",
                                                    "machines", "notes", "inbox")]
            for f in files:
                if not f.endswith((".py", ".md", ".json", ".tmpl", ".txt")) or f in ("settings.local.json", "installed.json"):
                    continue
                with open(os.path.join(base, f), encoding="utf-8", errors="replace") as fh:
                    text = fh.read().lower()
                for w in self.FORBIDDEN:
                    if w in text and w not in self.ALLOW.get(f, set()):
                        bad.append("%s: %s" % (os.path.relpath(os.path.join(base, f), REPO), w))
        self.assertEqual(bad, [])

    def test_fresh_clone_state(self):
        with open(os.path.join(REPO, ".claude", "templates", "CLAUDE.bootstrap.md"), encoding="utf-8") as f:
            boot = f.read()
        self.assertIn("assistant-os:bootstrap", boot)
        with open(os.path.join(REPO, "CLAUDE.md"), encoding="utf-8") as f:
            self.assertEqual(f.read(), boot, "root CLAUDE.md must be the bootstrap file in the public repo")
        self.assertEqual(os.listdir(os.path.join(REPO, ".claude", "skills")), ["setup"])
        with open(os.path.join(REPO, ".claude", "modules.json"), encoding="utf-8") as f:
            reg = json.load(f)["modules"]
        for name, mod in reg.items():
            for sk in mod.get("skills") or []:
                self.assertTrue(os.path.exists(os.path.join(REPO, ".claude", "modules", name, "skills", sk, "SKILL.md")),
                                "%s/%s" % (name, sk))
            for h in mod.get("hooks") or []:
                self.assertTrue(os.path.exists(os.path.join(REPO, ".claude", "scripts", h["script"])), h["script"])


class TestOnboarding(Base):
    def test_incomplete_profile_is_reminded_until_filled(self):
        out, _ = self.hook("hook.py", ["start"])
        self.assertIn("[Onboarding]", out["additionalContext"])
        self.assertIn("address_as", out["additionalContext"])
        r = self.run_script("onboarding.py", ["set", "address_as=Sam", "tone=short and direct",
                                              "role=hardware engineer", "current_work=a PCB", "goals=ship v2",
                                              "devices=Windows laptop", "language=English"])
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        self.assertIn("profile complete", r.stdout.decode("utf-8"))
        out, _ = self.hook("hook.py", ["start"])
        self.assertNotIn("[Onboarding]", out["additionalContext"])
        core = self.read("memory", "Core.md")
        self.assertIn("**Role:** hardware engineer", core)
        self.assertEqual(core.count("<!-- profile:start -->"), 1)

    def test_skip_stops_the_reminder_for_that_field(self):
        self.run_script("onboarding.py", ["skip", "goals"])
        r = self.run_script("onboarding.py", ["missing"])
        self.assertNotIn("goals", r.stdout.decode("utf-8").split())

    def test_renaming_the_assistant_regenerates_identity(self):
        self.run_script("onboarding.py", ["set", "assistant_name=Mentor"])
        cfg = json.loads(self.read(".claude", "installed.json"))
        self.assertEqual(cfg["assistant_name"], "Mentor")
        out, _ = self.hook("hook.py", ["start"])
        self.assertIn("Identity: Mentor", out["additionalContext"])
        self.run_script("onboarding.py", ["set", "assistant_name=Ada"])


class TestNumberedLayout(Base):
    modules = "lesson-areas"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        r = cls.run_script("setup.py", ["init", "--layout", "numbered"])
        assert r.returncode == 0, r.stdout + r.stderr

    def test_numbered_folders_exist(self):
        for name in ("100-Command-Center", "300-Projects", "500-Knowledge", "900-Archive"):
            self.assertTrue(os.path.exists(self.path("notes", name, "README.md")), name)

    def test_area_index_injected_once_per_session(self):
        self.write("memory/lessons/areas.json", json.dumps({"areas": {
            "hardware": {"extensions": [".kicad_pcb"], "path_pattern": "datasheet"}}}))
        self.write("memory/lessons/INDEX-hardware.md", "# Hardware\n- [Read the stackup](x.md) — never assume it\n")
        payload = {"session_id": SID, "tool_name": "Read",
                   "tool_input": {"file_path": "C:\\work\\board\\main.kicad_pcb"}}
        out, _ = self.hook("area_lessons.py", payload=payload)
        self.assertIn("never assume it", out["additionalContext"])
        out, _ = self.hook("area_lessons.py", payload=payload)
        self.assertEqual(out, {})
        out, _ = self.hook("area_lessons.py", payload={"session_id": SID, "tool_name": "Read",
                                                        "tool_input": {"file_path": "C:/notes/todo.md"}})
        self.assertEqual(out, {})


class TestContextFill(Base):
    def transcript(self, tokens, sid, extra=None):
        p = self.path("log", "t.jsonl")
        rows = [{"type": "user", "sessionId": sid, "message": {"content": extra or "hi"}},
                {"type": "assistant", "sessionId": sid,
                 "message": {"usage": {"input_tokens": 10, "cache_read_input_tokens": tokens}}}]
        self.write("log/t.jsonl", "\n".join(json.dumps(r) for r in rows) + "\n")
        return p

    def stop(self, path, sid=SID, active=False):
        r = self.run_script("context_fill.py", payload={"session_id": sid, "transcript_path": path,
                                                        "stop_hook_active": active})
        out = r.stdout.decode("utf-8").strip()
        return json.loads(out) if out else {}

    def test_reminds_once_past_threshold_then_after_repeat(self):
        sid = "ctx-1"
        p = self.transcript(120000, sid)
        self.assertEqual(self.stop(p, sid), {})
        p = self.transcript(210000, sid)
        self.assertEqual(self.stop(p, sid).get("decision"), "block")
        self.assertEqual(self.stop(p, sid), {})            # same size: no second reminder
        self.assertEqual(self.stop(p, sid, active=True), {})

    def test_opt_out_message(self):
        p = self.transcript(300000, "ctx-2", extra="quick one [no-save]")
        self.assertEqual(self.stop(p, "ctx-2"), {})
        p = self.transcript(300000, "ctx-3")
        self.assertEqual(self.stop(p, "ctx-3").get("decision"), "block")


if __name__ == "__main__":
    unittest.main(verbosity=1)
